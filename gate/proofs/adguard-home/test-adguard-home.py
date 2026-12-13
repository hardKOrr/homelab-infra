#!/usr/bin/env python3
"""Execute AdGuard Home setup/credential decisions against its first-run API contract."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

ROLE = ROOT / 'ansible/roles/adguard-home'
init_plugin_loader()


def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())


class API(BaseHTTPRequestHandler):
    password = ''
    writes = 0
    unavailable = False
    recover_on_start = False
    service_error = False

    def log_message(self, *args):
        pass

    def respond(self, status, body):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        if API.unavailable and not (API.recover_on_start and API.resume.exists()):
            self.connection.shutdown(2)
            self.connection.close()
        elif API.service_error:
            self.respond(503, {})
        elif self.path == '/control/install/get_addresses':
            self.respond(403 if API.password else 200, {})
        elif self.path == '/control/status':
            auth = 'Basic ' + base64.b64encode(('admin:' + API.password).encode()).decode()
            self.respond(200 if API.password and self.headers.get('Authorization') == auth else 401, {})
        else:
            self.respond(404, {})

    def do_POST(self):
        assert self.path == '/control/install/configure'
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert not API.password
        assert body['username'] == 'admin'
        assert len(body['password']) >= 32
        assert body['web'] == {'ip': '0.0.0.0', 'port': 3000}
        assert body['dns'] == {'ip': '0.0.0.0', 'port': 53}
        # Credentials must already be durable before setup.
        assert json.loads(API.vault.read_text())['admin_password'] == body['password']
        API.password = body['password']
        API.writes += 1
        self.respond(200, {})


# Substitute external Compose and Vault I/O, retaining production preflight ordering.
def instrument(tasks, tmp):
    for task in tasks:
        if 'block' in task:
            instrument(task['block'], tmp)
        include = task.get('ansible.builtin.include_tasks', '')
        if include in ('credentials.yml', 'setup.yml'):
            task['ansible.builtin.include_tasks'] = str(tmp / include)
        elif include.endswith('register-secret.yml'):
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.set_fact'] = {'fixture_masked': True}
        elif include.endswith('upsert-item.yml'):
            task['ansible.builtin.include_tasks'] = str(tmp / 'vault.yml')
        elif include.endswith('compose-start-existing.yml'):
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.copy'] = {'dest': '{{ fixture_resume_file }}', 'content': 'started', 'mode': '0600'}
        elif include.endswith('compose-deploy.yml'):

            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.copy'] = {'dest': '{{ fixture_compose_file }}', 'content': 'changed', 'mode': '0600'}


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / 'ansible.cfg').write_text('[defaults]\n')
        (tmp / 'vault.yml').write_text(yaml.safe_dump([
            {'name': 'Fixture durable Vault write', 'ansible.builtin.copy': {
                'dest': '{{ fixture_vault_file }}', 'content': '{{ vault_item_fields | to_json }}', 'mode': '0600'}},
            {'name': 'Fixture refresh Vault facts', 'ansible.builtin.set_fact': {
                'homelabinfra_vault': "{{ {'apps': {instance: vault_item_fields}} }}"}},
        ]))
        for name in ['main.yml', 'setup.yml', 'credentials.yml', 'restore-verified.yml']:
            tasks = load(name)
            instrument(tasks, tmp)
            (tmp / name).write_text(yaml.safe_dump(tasks, sort_keys=False))
        for name, actual, stored, config, success, writes in [
            ('fresh', '', '', False, True, 1),
            ('pending', '', 'p' * 32, False, True, 1),
            ('retained', 'kept-password', 'kept-password', True, True, 0),
            ('drift', 'operator-password', 'stale-password', True, False, 0),
            ('missing', 'operator-password', '', True, False, 0),
            ('unavailable', 'kept-password', 'kept-password', True, True, 0),
            ('unavailable-drift', 'operator-password', 'stale-password', True, False, 0),
            ('still-unavailable', 'kept-password', 'kept-password', True, False, 0),
            ('service-error', 'kept-password', 'kept-password', True, False, 0),
            ('unfinished-config', '', '', True, True, 1),
        ]:
            API.password, API.writes = actual, 0
            API.unavailable = 'unavailable' in name
            API.recover_on_start = name != 'still-unavailable'
            API.service_error = name == 'service-error'
            API.resume = tmp / (name + '.resume')
            data = tmp / name
            (data / 'conf').mkdir(parents=True)
            if config:
                (data / 'conf/AdGuardHome.yaml').write_text(yaml.safe_dump({'users': [{'name': 'admin'}] if actual else []}))
            API.vault = tmp / (name + '.json')
            compose = tmp / (name + '.compose')
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'vars': {'instance': 'fixture', 'app_config': {'app': {'data_path': str(data)}},
                              'adguard_api_url': f'http://127.0.0.1:{server.server_port}',
                              'fixture_vault_file': str(API.vault), 'fixture_compose_file': str(compose),
                              'fixture_resume_file': str(API.resume),
                              'homelabinfra_vault': {'apps': {'fixture': {'admin_user': 'admin', 'admin_password': stored}}}},
                     'tasks': [{'ansible.builtin.include_tasks': str(tmp / 'main.yml')}]}]
            file = tmp / 'play.yml'
            file.write_text(yaml.safe_dump(play, sort_keys=False))
            env = dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'), ANSIBLE_NOCOLOR='1')
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-e', 'adguard_login_retries=1', str(file)], capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: {result.stdout}\n{result.stderr}'
            assert API.writes == writes
            assert API.vault.exists() == bool(writes)
            assert compose.exists() == success, f'{name}: Compose deployment wrote before authentication'
            assert API.resume.exists() == API.unavailable, f'{name}: unexpected existing-project start'
            if writes:
                assert json.loads(API.vault.read_text())['admin_password'] == API.password
                if name == 'pending':
                    assert API.password == stored
            else:
                assert API.password == actual
            print(f'{name}: PASS')
        for name, actual, success in [('restore', 'source-password', True), ('restore-drift', 'older-password', False)]:
            API.password, API.writes, API.unavailable, API.service_error = actual, 0, False, False
            API.vault = tmp / (name + '.json')
            play[0]['vars'].update(
                fixture_vault_file=str(API.vault), restore_source_instance='source',
                app_config={'app': {'port': server.server_port, 'data_path': '/opt/fixture/data'}},
                homelabinfra_vault={'apps': {'source': {'admin_user': 'admin', 'admin_password': 'source-password'}}})
            play[0]['tasks'] = [{'ansible.builtin.include_tasks': str(tmp / 'restore-verified.yml')}]
            file.write_text(yaml.safe_dump(play, sort_keys=False))
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-e', 'adguard_login_retries=1', str(file)], capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: unexpected restore exit'
            assert API.vault.exists() == success
            assert API.writes == 0
            if success:
                assert json.loads(API.vault.read_text())['admin_password'] == 'source-password'
            print(f'{name}: PASS')
finally:
    server.shutdown()

config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/adguard-home.yml').read_text())['adguard_home_defaults']
context = {'app_config': config, 'instance': 'fixture', 'ansible_managed': 'fixture', 'ansible_host': '192.0.2.53'}
context['app_config']['app']['data_path'] = '/opt/fixture/data'
compose = yaml.safe_load(Templar(loader=DataLoader(), variables=context).template((ROLE / 'templates/docker-compose.yml.j2').read_text()))
service = compose['services']['adguard-home']
assert service['ports'] == ['3000:3000', '192.0.2.53:53:53/tcp', '192.0.2.53:53:53/udp']
assert service['volumes'] == ['/opt/fixture/data/conf:/opt/adguardhome/conf', '/opt/fixture/data/work:/opt/adguardhome/work']
assert config['hosting']['supported'] == ['docker-vm']
assert config['routing']['identity'] == 'catalog'
for name, shared in [('backup.yml', 'pbs-client-backup.yml'), ('restore.yml', 'restore-swap.yml')]:
    inputs = next(t['vars'] for t in load(name) if t.get('ansible.builtin.include_tasks', '').endswith(shared))
    prefix = 'pbs_client' if name == 'backup.yml' else 'recovery_swap'
    assert inputs[prefix + '_stop_services'] == ['{{ app_config.app.service_name }}']
    assert 'data.pxar' in str(inputs[prefix + '_archives'])
# Render the production network rules with inherited defaults and multiple networks.
vars_ = {'homelabinfra_config': {'networks': {'default': {'gateway': '192.0.2.1'}, 'other': {'gateway': '198.51.100.1'}}}}
prepare = load('deploy-prepare.yml')
for task in prepare:
    if 'ansible.builtin.set_fact' in task:
        vars_.update(Templar(loader=DataLoader(), variables=vars_).template(task['ansible.builtin.set_fact']))
rules = vars_['firewall_extra_egress']
assert len(rules) == 4
assert {(r['interface_host'], r['protocol']) for r in rules} == {(h, p) for h in ['192.0.2.1', '198.51.100.1'] for p in ['TCP', 'UDP']}
assert all(r['port'] == '53' and r['to_guest'] and r['sequence_before_base'] for r in rules)
print('runtime, network and shared recovery inputs: PASS')

start = yaml.safe_load((ROOT / 'ansible/tasks/stack/compose-start-existing.yml').read_text())[-1]['community.docker.docker_compose_v2']
assert start == {'project_src': '{{ compose_project_dir }}', 'state': 'present', 'recreate': 'never', 'pull': 'never', 'build': 'never'}
