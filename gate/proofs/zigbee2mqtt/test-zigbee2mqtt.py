#!/usr/bin/env python3
"""Exercise real coordinator ownership tasks and render Zigbee2MQTT's runtime contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml
from jinja2 import Environment, StrictUndefined

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT


def read(path):
    return yaml.safe_load((ROOT / path).read_text())


def ownership():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'apps').mkdir()
        variables = {'_luv_config_dir': str(root),
                     '_luv_vars_file': str(ROOT / 'ansible/vars/main.yml'),
                     'homelabinfra_config': {}, 'homelabinfra_infra': {},
                     'homelabinfra_vault': {}}
        executable = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'))
        cases = 0
        for kind in ('network', 'usb'):
            radio = {'coordinator': kind, 'coordinator_device': 'radio-one', 'usb_mapping': ''} if kind == 'network' else {
                'coordinator': kind, 'usb_mapping': 'radio-one'}
            for current, peer in [('home-assistant-one', 'zigbee2mqtt-one'),
                                  ('zigbee2mqtt-one', 'home-assistant-one')]:
                for mode in ('alone', 'conflict', 'different', 'disabled'):
                    for old in (root / 'apps').glob('*.yml'):
                        old.unlink()
                    (root / 'apps' / (current + '.yml')).write_text(yaml.safe_dump({'app': radio}))
                    if mode != 'alone':
                        other = dict(radio)
                        if mode == 'different':
                            other['coordinator_device' if kind == 'network' else 'usb_mapping'] = 'radio-two'
                        if mode == 'disabled':
                            other = {'coordinator': 'usb', 'usb_mapping': ''}
                        (root / 'apps' / (peer + '.yml')).write_text(yaml.safe_dump({'app': other}))
                    play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                             'vars': {**variables, 'instance': current, 'app_config': {'app': radio}},
                             'tasks': [{'name': 'Check ownership', 'ansible.builtin.include_tasks': str(
                                 ROOT / 'ansible/tasks/apps/coordinator-ownership.yml')}]}]
                    path = root / 'play.yml'
                    path.write_text(yaml.safe_dump(play))
                    result = subprocess.run([str(executable), '-i', 'localhost,', str(path)], env=env,
                                            text=True, capture_output=True, timeout=60)
                    if mode == 'conflict':
                        assert result.returncode != 0 and 'Coordinator ownership conflict:' in result.stdout, result.stdout[-3000:]
                        assert current in result.stdout and peer in result.stdout
                    else:
                        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1500:]
                    cases += 1
        print(f'coordinator ownership: {cases} real Ansible cases PASS')


def rendering():
    defaults = read('ansible/vars/app-defaults/zigbee2mqtt.yml')['zigbee2mqtt_defaults']
    assert defaults['hosting'] == {'method': 'docker', 'supported': ['docker-vm'], 'impossible': {}}
    assert defaults['routing']['identity'] == 'forward_auth'
    role = ROOT / 'ansible/roles/zigbee2mqtt'
    env = Environment(undefined=StrictUndefined)
    env.filters['to_json'] = json.dumps
    for kind in ('network', 'usb'):
        app = {**defaults['app'], 'data_path': '/srv/z2m/data', 'coordinator': kind,
               'serial_port': 'tcp://192.0.2.10:6638' if kind == 'network' else '/dev/ttyUSB0',
               'mqtt': {'host': '192.0.2.20', 'port': 1883, 'username': 'zigbee2mqtt-one',
                        'password': 'proof-quoted-password"$'}}
        compose = yaml.safe_load(env.from_string((role / 'templates/docker-compose.yml.j2').read_text()).render(
            instance='zigbee2mqtt-one', app_config={'app': app}, zigbee2mqtt_fqdn='zigbee2mqtt.example.com'))
        service = compose['services']['zigbee2mqtt']
        settings = service['environment']
        assert settings['ZIGBEE2MQTT_CONFIG_SERIAL_PORT'] == app['serial_port']
        assert settings['ZIGBEE2MQTT_CONFIG_MQTT_PASSWORD'] == app['mqtt']['password']
        assert settings['ZIGBEE2MQTT_CONFIG_HOMEASSISTANT_ENABLED'] == 'true'
        assert settings['ZIGBEE2MQTT_CONFIG_MQTT_BASE_TOPIC'] == 'zigbee2mqtt-one'
        assert not any('NETWORK_KEY' in key or 'PAN_ID' in key for key in settings)
        assert ('devices' in service) == (kind == 'usb')
        assert service['volumes'] == ['/srv/z2m/data:/app/data']
    seed = yaml.safe_load((role / 'templates/configuration.yaml.j2').read_text())
    assert seed['advanced'] == dict(network_key='GENERATE', pan_id='GENERATE', ext_pan_id='GENERATE')
    deploy = read('ansible/roles/zigbee2mqtt/tasks/main.yml')[0]['vars']
    assert deploy['compose_files'][0]['force'] is False
    backup = read('ansible/roles/zigbee2mqtt/tasks/backup.yml')
    archive = next(t['vars'] for t in backup if 'pbs_client_archives' in t.get('vars', {}))
    assert archive['pbs_client_archives'] == [{'name': 'data.pxar', 'path': '{{ app_config.app.data_path }}'}]
    assert archive['pbs_client_stop_services'] == ['{{ app_config.app.service_name }}']
    restore = read('ansible/roles/zigbee2mqtt/tasks/restore.yml')[-1]['vars']
    assert restore['recovery_swap_archives'] == ['data.pxar']
    assert restore['recovery_swap_paths'][0]['path'] == '{{ app_config.app.data_path }}'
    for slug in ('home-assistant', 'zigbee2mqtt'):
        prepare = read(f'ansible/roles/{slug}/tasks/deploy-prepare.yml')
        assert prepare[0]['ansible.builtin.include_tasks'].endswith('/coordinator-ownership.yml')
    print('runtime rendering and recovery inputs PASS')


if __name__ == '__main__':
    rendering()
    ownership()
