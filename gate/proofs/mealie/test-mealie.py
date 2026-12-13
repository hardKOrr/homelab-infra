#!/usr/bin/env python3
"""Run Mealie's credential tasks against an API fixture and render its runtime contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

ROLE = ROOT / 'ansible/roles/mealie'
init_plugin_loader()


def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())


class API(BaseHTTPRequestHandler):
    password = 'MyPassword'
    writes = 0
    unavailable = False

    def log_message(self, *args):
        pass

    def respond(self, status, body):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        assert self.path == '/api/auth/token'
        body = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
        if API.unavailable:
            self.respond(503, {})
        elif body.get('username') == ['changeme@example.com'] and body.get('password') == [API.password]:
            self.respond(200, {'access_token': 'fixture-token'})
        else:
            self.respond(401, {})

    def do_PUT(self):
        assert self.path == '/api/users/password'
        assert self.headers['Authorization'] == 'Bearer fixture-token'
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert body['currentPassword'] == API.password
        assert len(body['newPassword']) >= 32
        API.password = body['newPassword']
        API.writes += 1
        self.respond(200, {'message': 'updated'})


# Substitute only the external Vault and masking I/O; execute the actual decisions and URI tasks.
def instrument(tasks):
    for task in tasks:
        if 'block' in task:
            instrument(task['block'])
        include = task.get('ansible.builtin.include_tasks', '')
        if include.endswith('register-secret.yml'):
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.set_fact'] = {'fixture_masked': True}
        elif include.endswith('upsert-item.yml'):
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.copy'] = {
                'dest': '{{ fixture_vault_file }}', 'content': '{{ vault_item_fields | to_json }}', 'mode': '0600'}


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'ansible.cfg').write_text('[defaults]\n')
        tasks = load('credentials.yml')
        instrument(tasks)
        for name, actual, stored, success, writes in [
            ('fresh', 'MyPassword', '', True, 1),
            ('retained', 'kept-password', 'kept-password', True, 0),
            ('drift', 'operator-password', 'stale-password', False, 0),
            ('pending', 'MyPassword', 'p' * 32, True, 1),
            ('stored-default', 'MyPassword', 'MyPassword', True, 1),
            ('unavailable', 'kept-password', 'kept-password', False, 0),
        ]:
            API.password, API.writes, API.unavailable = actual, 0, name == 'unavailable'
            vault = tmp / (name + '.json')
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'vars': {'instance': 'fixture', 'app_config': {'app': {'data_path': '/opt/fixture/data'}},
                              'mealie_api_url': f'http://127.0.0.1:{server.server_port}/api',
                              'fixture_vault_file': str(vault),
                              'homelabinfra_vault': {'apps': {'fixture': {'admin_password': stored}}}},
                     'tasks': tasks}]
            file = tmp / 'play.yml'
            file.write_text(yaml.safe_dump(play, sort_keys=False))
            env = dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'),
                       ANSIBLE_NOCOLOR='1')
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)],
                                    capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: unexpected play exit {result.returncode}'
            assert API.writes == writes, f'{name}: unexpected API changes'
            assert vault.exists() == bool(writes), f'{name}: unexpected Vault write'
            if writes:
                saved = json.loads(vault.read_text())
                assert saved['admin_password'] == API.password != 'MyPassword'
                if name == 'pending':
                    assert API.password == stored
            else:
                assert API.password == actual
            print(f'{name}: PASS')
        restore_tasks = load('restore-verified.yml')
        instrument(restore_tasks)
        for name, actual, success in [('restore', 'source-password', True), ('restore-drift', 'older-password', False)]:
            API.password, API.writes, API.unavailable = actual, 0, False
            vault = tmp / (name + '.json')
            play[0]['vars'].update(
                fixture_vault_file=str(vault), restore_source_instance='source',
                app_config={'app': {'port': server.server_port, 'data_path': '/opt/fixture/data'}},
                homelabinfra_vault={'apps': {'source': {'admin_password': 'source-password'}}})
            play[0]['tasks'] = restore_tasks
            file.write_text(yaml.safe_dump(play, sort_keys=False))
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)],
                                    capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: unexpected restore exit'
            assert vault.exists() == success
            assert API.writes == 0
            if success:
                assert json.loads(vault.read_text())['admin_password'] == API.password
            print(f'{name}: PASS')
finally:
    server.shutdown()
    server.server_close()

config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/mealie.yml').read_text())['mealie_defaults']
config['app']['data_path'] = '/opt/fixture/data'
context = {'app_config': config, 'instance': 'fixture', 'mealie_fqdn': 'recipes.example.com',
           'homelabinfra_config': {}, 'ansible_managed': 'fixture'}
compose = yaml.safe_load(Templar(loader=DataLoader(), variables=context).template(
    (ROLE / 'templates/docker-compose.yml.j2').read_text()))
service = compose['services']['mealie']
assert service['environment']['DB_ENGINE'] == 'sqlite'
assert service['environment']['BASE_URL'] == 'https://recipes.example.com'
assert service['volumes'] == ['/opt/fixture/data:/app/data']
assert config['hosting']['supported'] == ['docker-vm', 'docker-lxc']
assert config['hosting']['impossible'] == {}
backup = next(t['vars'] for t in load('backup.yml') if t.get('ansible.builtin.include_tasks', '').endswith('pbs-client-backup.yml'))
assert backup['pbs_client_archives'] == [{'name': 'data.pxar', 'path': '{{ app_config.app.data_path }}'}]
assert backup['pbs_client_stop_services'] == ['{{ app_config.app.service_name }}']
restore = next(t['vars'] for t in load('restore.yml') if t.get('ansible.builtin.include_tasks', '').endswith('restore-swap.yml'))
assert restore['recovery_swap_archives'] == ['data.pxar']
assert restore['recovery_swap_stop_services'] == backup['pbs_client_stop_services']
assert restore['recovery_swap_paths'][0]['path'] == '{{ app_config.app.data_path }}'
assert restore['recovery_swap_paths'][0]['owner'] == '1000'
assert load('main.yml')[1]['ansible.builtin.include_tasks'] == 'credentials.yml'
print('runtime and shared recovery inputs: PASS')
