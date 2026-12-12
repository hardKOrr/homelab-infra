#!/usr/bin/env python3
"""Prove named MQTT consumers: password-file lifecycle and Home Assistant config flows.

Usage: python3 gate/proofs/mosquitto/test-consumers.py [--docker]
The default gate uses a controlled mosquitto_passwd adapter; --docker runs the same
reconciliation against the shipped image's actual password file and authenticates MQTT.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import uuid

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

SCRIPT = ROOT / 'ansible/tasks/mqtt/scripts/password-file.py'
spec = importlib.util.spec_from_file_location('mqtt_password_file', SCRIPT)
password_file = importlib.util.module_from_spec(spec)
spec.loader.exec_module(password_file)


def lifecycle(real):
    image = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/mosquitto.yml').read_text())['mosquitto_defaults']['app']['image']
    name = 'mqtt-proof-' + uuid.uuid4().hex[:10]
    run = subprocess.run
    def docker(*args, check=True):
        return run(['docker', *args], capture_output=True, text=True, check=check, timeout=45)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        root.chmod(0o777)
        passwd = root / 'passwd'
        passwd.write_text('')
        config = root / 'mosquitto.conf'
        config.write_text('listener 1883\nallow_anonymous false\npassword_file /mosquitto/data/passwd\n')
        calls = []
        def adapter(argv, **kwargs):
            calls.append(argv)
            if real:
                result = run(argv, **kwargs, timeout=45)
                if argv[1] == 'exec':
                    passwd.write_text(docker('exec', name, 'cat', '/mosquitto/data/passwd').stdout)
                return result
            if argv[1] == 'exec':
                lines = passwd.read_text().splitlines()
                if '-b' in argv:
                    lines.append(argv[-2] + ':$7$101$fixture-salt$fixture-hash')
                else:
                    lines = [line for line in lines if line.split(':', 1)[0] != argv[-1]]
                passwd.write_text('\n'.join(lines) + ('\n' if lines else ''))
            return subprocess.CompletedProcess(argv, 0)
        def apply(user, state, password='proof-only-password'):
            with patch.object(password_file.subprocess, 'run', adapter):
                return password_file.reconcile(dict(username=user, state=state, password=password,
                                                    container=name, path=str(passwd)))
        try:
            if real:
                root.chmod(0o755)
                docker('volume', 'create', '--label', 'ao.session=' + os.environ['AO_SESSION_ID'], name)
                docker('run', '--rm', '--label', 'ao.session=' + os.environ['AO_SESSION_ID'],
                       '-v', name + ':/mosquitto/data', '--entrypoint', 'sh', image, '-c',
                       'touch /mosquitto/data/passwd; chmod 600 /mosquitto/data/passwd; chown -R 1883:1883 /mosquitto/data')
                docker('run', '-d', '--name', name, '--user', '1883:1883', '--label',
                       'ao.session=' + os.environ['AO_SESSION_ID'], '-v', name + ':/mosquitto/data',
                       '-v', str(config) + ':/mosquitto/config/mosquitto.conf:ro', image)
            assert apply('frigate-one', 'present') == {'changed': True}
            first = passwd.read_bytes()
            assert b'frigate-one:$7$' in first
            first_stat = passwd.stat()
            assert apply('frigate-one', 'present', 'different-password') == {'changed': False}
            assert passwd.read_bytes() == first and passwd.stat().st_mtime_ns == first_stat.st_mtime_ns
            assert apply('home-assistant-one', 'present') == {'changed': True}
            both = passwd.read_text().splitlines()
            assert apply('frigate-one', 'absent') == {'changed': True}
            assert passwd.read_text().splitlines() == [line for line in both if line.startswith('home-assistant-one:')]
            kept = passwd.read_bytes()
            assert apply('frigate-one', 'absent') == {'changed': False}
            assert passwd.read_bytes() == kept
            assert apply('frigate-one', 'present') == {'changed': True}
            if real:
                # A bounded retry lives in the client container, only for broker startup.
                accepted = docker('exec', name, 'sh', '-c',
                    'for n in 1 2 3 4 5; do mosquitto_pub -h 127.0.0.1 -t proof -m ok '
                    '-u frigate-one -P proof-only-password && exit 0; done; exit 1', check=False)
                assert accepted.returncode == 0, accepted.stderr
                assert apply('frigate-one', 'absent') == {'changed': True}
                refused = docker('exec', name, 'mosquitto_pub', '-h', '127.0.0.1', '-t', 'proof', '-m', 'denied',
                                 '-u', 'frigate-one', '-P', 'proof-only-password', check=False)
                assert refused.returncode == 5, refused.stderr
                assert docker('exec', name, 'mosquitto_pub', '-h', '127.0.0.1', '-t', 'proof', '-m', 'ok',
                              '-u', 'home-assistant-one', '-P', 'proof-only-password', check=False).returncode == 0
            assert len([c for c in calls if c[1] == 'kill']) >= 6
        finally:
            if real:
                docker('rm', '-f', name, check=False)
                docker('volume', 'rm', name, check=False)
    print('MQTT password file: add, byte-identical keep, exact remove, repeat remove and redeploy PASS')


def ha_flows():
    source = (ROOT / 'ansible/roles/home-assistant/files/coordinator-setup.py').read_text()
    client = {}
    exec(compile(source.split('\ntry:\n    main()')[0], 'coordinator-setup.py', 'exec'), client)
    client['LOAD_SECONDS'] = 0
    entries = []
    writes = []
    login = {'username': 'home-assistant-one', 'password': 'proof-mqtt-password',
             'instance': 'broker-one', 'host': '192.0.2.20', 'port': 1884}
    def call(url, body=None, auth=None, form=False):
        path = url.removeprefix(client['BASE'])
        if path == '/api/onboarding':
            return [{'step': 'user', 'done': True}]
        if path == '/api/config/config_entries/entry':
            return entries
        writes.append((path, body))
        if path == '/api/config/config_entries/flow':
            assert body == {'handler': 'mqtt', 'show_advanced_options': True}
            return {'type': 'form', 'flow_id': 'mqtt-flow', 'step_id': 'broker',
                    'data_schema': [{'name': k, 'required': True} for k in ('broker', 'port', 'username', 'password', 'protocol', 'other_settings')]}
        if path.endswith('/mqtt-flow'):
            assert body == {'broker': login['host'], 'port': login['port'],
                            'username': login['username'], 'password': login['password'],
                            'protocol': '3.1.1', 'other_settings': {'transport': 'tcp',
                            'set_client_cert': False, 'set_ca_cert': 'off'}}
            entries.append({'domain': 'mqtt', 'entry_id': 'mqtt-one', 'state': 'loaded'})
            return {'type': 'create_entry'}
        raise AssertionError(path)
    client.update(call=call, sign_in=lambda *_: 'token', promote_http_config=lambda *_: None)
    def invoke():
        out = io.StringIO()
        with patch('sys.stdin', io.StringIO(json.dumps({'mqtt': login}))), contextlib.redirect_stdout(out):
            client['main']()
        assert login['password'] not in out.getvalue()
        return json.loads(out.getvalue())
    assert invoke()['entries'] == {'mqtt': 'loaded'}
    assert len(writes) == 2
    writes.clear()
    assert invoke()['entries'] == {'mqtt': 'loaded'} and not writes
    # Existing integrations are never reconfigured or reloaded, even when broken.
    entries[0]['state'] = 'setup_error'
    assert invoke()['entries'] == {'mqtt': 'setup_error'} and not writes
    print('Home Assistant MQTT config flow: create once and leave existing entries unchanged PASS')


def controller():
    # Use actual controller tasks and loader with controlled Vault/remote-command seams.
    # The login helper itself is exercised against a password file above.
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'apps').mkdir()
        (root / 'apps/broker-one.yml').write_text('app:\n  data_path: /srv/mqtt-state\n')
        source = yaml.safe_load((ROOT / 'ansible/tasks/mqtt/deploy-consumer.yml').read_text())
        for task in source:
            include = task.get('ansible.builtin.include_tasks', '')
            if include == 'resolve-broker.yml':
                task['ansible.builtin.include_tasks'] = str(ROOT / 'ansible/tasks/mqtt/resolve-broker.yml')
            elif include == '../register-secret.yml':
                task['ansible.builtin.include_tasks'] = str(ROOT / 'ansible/tasks/register-secret.yml')
            elif include == '../bitwarden/upsert-item.yml':
                task['ansible.builtin.include_tasks'] = str(root / 'upsert.yml')
            elif include == 'password-file.yml':
                task['ansible.builtin.include_tasks'] = str(root / 'password.yml')
        (root / 'deploy.yml').write_text(yaml.safe_dump(source))
        (root / 'upsert.yml').write_text(yaml.safe_dump([{'name': 'Capture canonical upsert',
            'ansible.builtin.set_fact': {
                'captured_fields': '{{ vault_item_fields }}',
                'homelabinfra_vault': "{{ homelabinfra_vault | combine({'apps': {instance: vault_item_fields}}, recursive=True) }}"}}]))
        (root / 'password.yml').write_text(yaml.safe_dump([{'name': 'Check broker delegation inputs',
            'ansible.builtin.assert': {'that': [
                "_mqtt_guest == 'owned-broker'", "_mqtt_broker_config.app.data_path == '/srv/mqtt-state'",
                "mqtt_login_state == 'present'", "_mqtt_password | length > 0",
                "hostvars[_mqtt_guest].ansible_user == homelabinfra_config.ansible.ssh_user"]}}]))
        variables = dict(instance='frigate-one', app_config={'app': {'mqtt': {'instance': 'broker-one'}},
            'firewall': {'egress': [{'name': 'existing', 'port': 443, 'destination': '192.0.2.90'}]}},
            homelabinfra_proxmox_inventory_complete=True,
            homelabinfra_config={'ansible': {'ssh_user': 'broker-operator'}},
            homelabinfra_vault={'apps': {'frigate-one': {'camera_credentials': '{}'}}},
            homelabinfra_infra={'apps': {'broker-one': {'provider': 'mosquitto', 'host': '192.0.2.20', 'port': 1884}}},
            _luv_vars_file=str(ROOT / 'ansible/vars/main.yml'), _luv_config_dir=directory,
            homelabinfra_no_log=False)
        checks = ["captured_fields.mqtt_username == instance", "captured_fields.mqtt_password | length == 32",
                  "homelabinfra_vault.apps[instance].camera_credentials == '{}'",
                  "app_config.app.mqtt.host == '192.0.2.20'", "app_config.app.mqtt.port == 1884",
                  "app_config.app.mqtt.username == instance", "app_config.firewall.egress | length == 2",
                  "app_config.firewall.egress[1].destination == '192.0.2.20'",
                  "app_config.firewall.egress[1].port == 1884"]
        tasks = [{'name': 'Named consumer', 'ansible.builtin.include_tasks': str(root / 'deploy.yml')},
                 {'name': 'Verify generated connection', 'ansible.builtin.assert': {'that': checks}},
                 {'name': 'Keep password for repeat', 'ansible.builtin.set_fact': {
                     'first_password': '{{ _mqtt_password }}',
                     'app_config': variables['app_config']}},
                 {'name': 'Repeat consumer', 'ansible.builtin.include_tasks': str(root / 'deploy.yml')},
                 {'name': 'Verify repeat password', 'ansible.builtin.assert': {'that': [
                     '_mqtt_password == first_password', 'app_config.firewall.egress | length == 2']}}]
        play = root / 'play.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables, 'tasks': tasks}]))
        inventory = root / 'inventory.yml'
        inventory.write_text(yaml.safe_dump({'all': {'children': {'lab_app_broker_one': {'hosts': {
            'owned-broker': {'ansible_host': '192.0.2.20', 'proxmox_tags_parsed': ['_+lab', '_broker-one'],
                            'proxmox_vmid': 100, 'proxmox_node': 'pve-node', 'proxmox_vmtype': 'lxc'}}}}}}))
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'))
        executable = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
        def run(extra=None):
            return subprocess.run([str(executable), '-i', str(inventory), str(play), *(
                ['-e', json.dumps(extra)] if extra else [])], env=env, text=True, capture_output=True, timeout=60)
        result = run()
        assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
        for extra, message in [
            ({'app_config': {'app': {'mqtt': {'instance': 'missing-broker'}}}}, 'missing-broker'),
            ({'app_config': {'app': {'mqtt': {'instance': 'broker-one', 'host': '192.0.2.30'}}}}, 'app.mqtt.host'),
            ({'homelabinfra_infra': {'apps': {'broker-one': {'provider': 'redis'}}}}, 'Run Deploy App'),
        ]:
            result = run(extra)
            assert result.returncode != 0 and message in result.stdout, result.stdout[-3000:]
        remove = yaml.safe_load((ROOT / 'ansible/tasks/mqtt/remove-consumer.yml').read_text())
        for task in remove:
            include = task.get('ansible.builtin.include_tasks', '')
            task['ansible.builtin.include_tasks'] = str(
                ROOT / 'ansible/tasks/mqtt/resolve-broker.yml' if include == 'resolve-broker.yml'
                else root / 'remove-password.yml')
        (root / 'remove.yml').write_text(yaml.safe_dump(remove))
        (root / 'remove-password.yml').write_text(yaml.safe_dump([
            {'name': 'Simulate failed password helper', 'ansible.builtin.fail': {'msg': 'password helper failed'},
             'when': 'test_helper_fail | default(false) | bool'},
            {'name': 'Check removal inputs', 'ansible.builtin.assert': {'that': [
                "mqtt_login_state == 'absent'", "_mqtt_guest == 'owned-broker'"]}},
            {'name': 'Count password helper calls', 'ansible.builtin.set_fact': {
                'removal_calls': '{{ removal_calls | int + 1 }}'}}]))
        variables.update(removal_calls=0, _mqtt_guest='stale-target')
        removal_tasks = [
            {'name': 'Remove MQTT login', 'ansible.builtin.include_tasks': str(root / 'remove.yml')},
            {'name': 'Repeat MQTT removal', 'ansible.builtin.include_tasks': str(root / 'remove.yml')},
            {'name': 'Verify removal calls', 'ansible.builtin.assert': {
                'that': ['removal_calls | int == expected_removal_calls | int']}}]
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                        'vars': variables, 'tasks': removal_tasks}]))
        result = run({'expected_removal_calls': 2})
        assert result.returncode == 0, result.stdout[-4000:]
        for extra, message in [
            ({'homelabinfra_infra': {'apps': {'broker-one': {
                'provider': 'mosquitto', 'host': '192.0.2.99', 'port': 1884}}}}, 'matching its'),
            ({'homelabinfra_infra': {'apps': {'broker-one': {'provider': 'redis'}}}}, 'Run Deploy App'),
            ({'test_helper_fail': True}, 'password helper failed'),
        ]:
            result = run(extra)
            assert result.returncode != 0 and message in result.stdout, result.stdout[-4000:]
        # Missing registry skips even with a surviving guest; no prior delegation leaks.
        result = run({'homelabinfra_infra': {'apps': {}}, 'expected_removal_calls': 0})
        assert result.returncode == 0 and 'Skipping MQTT login deletion' in result.stdout, result.stdout[-4000:]
        # A destroyed guest must skip before attempting to load a removed/broken config.
        inventory.write_text('all:\n  hosts:\n    localhost:\n      ansible_connection: local\n')
        (root / 'apps/broker-one.yml').write_text('app: [broken config')
        result = run({'expected_removal_calls': 0})
        assert result.returncode == 0 and 'Skipping MQTT login deletion' in result.stdout, result.stdout[-4000:]
        result = run({'homelabinfra_infra': {'apps': {}}, 'expected_removal_calls': 0})
        assert result.returncode == 0 and 'Skipping MQTT login deletion' in result.stdout, result.stdout[-4000:]
    print('MQTT removal: absent registry/guest skipped; present mismatch and helper failures remain fatal PASS')
    print('MQTT controller: generate/reuse, merged Vault item, endpoint, egress and missing/conflicting brokers PASS')


def doctor():
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / 'config'
        shutil.copytree(ROOT / 'gate/fixtures/config-loading/valid', config)
        (config / 'apps/frigate.yml').write_text(
            'app:\n  mqtt:\n    instance: broker-one\n    host: mqtt.example.test\n')
        result = subprocess.run(['bash', str(ROOT / 'ansible/scripts/config-doctor.sh'), str(config)],
                                capture_output=True, text=True, timeout=45)
        assert result.returncode != 0
        assert 'app.mqtt.instance' in result.stdout and 'app.mqtt.host' in result.stdout
    print('Config Doctor: conflicting app.mqtt.instance and app.mqtt.host reported PASS')


def frigate_templates():
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar
    os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
    init_plugin_loader()
    defaults = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/frigate.yml').read_text())['frigate_defaults']
    for method in ('docker', 'native', 'kubernetes'):
        for named in (False, True):
            mqtt = {'host': '192.0.2.20', 'port': 1884, 'username': 'frigate-one'}
            if named:
                mqtt['instance'] = 'broker-one'
            app = dict(defaults['app'], detector='cpu', cameras={}, hwaccel_args='', mqtt=mqtt)
            context = {'instance': 'frigate-one', 'frigate_fqdn': 'frigate.example.test',
                       'homelabinfra_config': {}, 'ansible_managed': 'managed',
                       '_frigate_mqtt_password': 'proof-password',
                       'app_config': dict(defaults, app=app, hosting={'method': method})}
            def render(path):
                return Templar(loader=DataLoader(), variables=context).template((ROOT / path).read_text())
            seed = render('ansible/roles/frigate/templates/config.yml.j2')
            assert yaml.safe_load(seed)['mqtt'] == dict(enabled=True, host='192.0.2.20', port=1884,
                                                        user='frigate-one', password='proof-password')
            if method == 'kubernetes':
                context['_frigate_seed_config'] = seed
                objects = list(yaml.safe_load_all(render('ansible/roles/frigate/templates/manifest.yaml.j2')))
                assert objects[0]['kind'] == ('Secret' if named else 'ConfigMap')
                assert objects[0]['stringData' if named else 'data']['config.yml'] == seed
                pod = next(o for o in objects if o['kind'] == 'Deployment')['spec']['template']['spec']
                volume = next(v for v in pod['volumes'] if v['name'] == 'seed')
                assert ('secret' if named else 'configMap') in volume
                assert 'umask 077;' in pod['initContainers'][0]['command'][-1]
    tasks = yaml.safe_load((ROOT / 'ansible/roles/frigate/tasks/kubernetes.yml').read_text())
    assert next(t for t in tasks if t['name'] == 'Frigate | Apply the workload manifest')['vars']['k8s_manifest_sensitive'] is True
    shared = yaml.safe_load((ROOT / 'ansible/tasks/kubernetes/apply-manifest.yml').read_text())
    assert all('k8s_manifest_sensitive' in t['no_log'] for t in shared
               if t['name'] in ('k8s apply | Compare the manifest with live state', 'k8s apply | Apply the manifest'))
    print('Frigate MQTT: named/manual seed on all methods, private Kubernetes Secret and hidden diff/apply PASS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker', action='store_true')
    args = parser.parse_args()
    lifecycle(args.docker)
    ha_flows()
    controller()
    doctor()
    frigate_templates()


if __name__ == '__main__':
    main()
