#!/usr/bin/env python3
"""Execute Gotify's credential reconciliation against a fake Gotify API, and render its files."""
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

ROLE = ROOT / 'ansible/roles/gotify'
init_plugin_loader()


class API(BaseHTTPRequestHandler):
    password = 'admin'
    apps = []
    writes = []

    def log_message(self, *args):
        pass

    def respond(self, status, body):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def authorized(self):
        return self.headers.get('Authorization') == 'Basic ' + base64.b64encode(('admin:' + API.password).encode()).decode()

    def body(self):
        return json.loads(self.rfile.read(int(self.headers['Content-Length'])))

    def do_GET(self):
        if not self.authorized():
            return self.respond(401, {})
        # Gotify sanitizes every token out of the list.
        self.respond(200, [dict(a, token='') for a in API.apps] if self.path == '/application' else {'name': 'admin', 'admin': True})

    def do_PUT(self):
        if not self.authorized():
            return self.respond(401, {})
        assert self.body() == {'regenerateToken': True}
        app = next(a for a in API.apps if '/application/%d/security' % a['id'] == self.path)
        app['token'] = 'R' + 'z' * 14
        API.writes.append('regenerate')
        self.respond(200, {'regenerateToken': {'token': app['token']}})

    def do_POST(self):
        if self.path == '/message':
            key = self.headers.get('X-Gotify-Key')
            return self.respond(400 if any(a['token'] == key for a in API.apps) else 401, {})
        if not self.authorized():
            return self.respond(401, {})
        body = self.body()
        if self.path == '/current/user/password':
            # The new password must already be durable in Vault before it is applied.
            assert json.loads(API.vault.read_text())['admin_password'] == body['pass']
            API.password = body['pass']
            API.writes.append('password')
            return self.respond(200, {})
        assert self.path == '/application' and body['name'] == 'homelab-infra'
        app = {'id': len(API.apps) + 1, 'name': body['name'], 'token': 'A' + str(len(API.apps)) * 14}
        API.apps.append(app)
        API.writes.append('application')
        self.respond(200, app)


def instrument(tasks, tmp):
    for task in tasks:
        if 'block' in task:
            instrument(task['block'], tmp)
        include = task.get('ansible.builtin.include_tasks', '')
        if include.endswith('register-secret.yml'):
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.set_fact'] = {'fixture_masked': True}
        elif include == 'application.yml':
            nested = yaml.safe_load((ROLE / 'tasks/application.yml').read_text())
            instrument(nested, tmp)
            (tmp / 'application.yml').write_text(yaml.safe_dump(nested, sort_keys=False))
            task['ansible.builtin.include_tasks'] = str(tmp / 'application.yml')
        elif include.endswith('upsert-item.yml'):
            task['ansible.builtin.include_tasks'] = str(tmp / 'vault.yml')


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / 'ansible.cfg').write_text('[defaults]\n')
        (tmp / 'vault.yml').write_text(yaml.safe_dump([
            {'name': 'Fixture durable Vault write', 'ansible.builtin.copy': {
                'dest': '{{ fixture_vault_file }}', 'content': '{{ vault_item_fields | to_json }}', 'mode': '0600'}},
        ]))
        tasks = yaml.safe_load((ROLE / 'tasks/credentials.yml').read_text())
        instrument(tasks, tmp)
        (tmp / 'credentials.yml').write_text(yaml.safe_dump(tasks, sort_keys=False))
        existing = {'id': 1, 'name': 'homelab-infra', 'token': 'Akeptkeptkeptk', 'messages': 3}
        # name, server password, stored item, server apps, success, writes
        for name, actual, stored, apps, success, writes in [
            ('fresh', 'admin', {}, [], True, ['password', 'application']),
            ('pending', 'admin', {'admin_user': 'admin', 'admin_password': 'p' * 32}, [], True, ['password', 'application']),
            ('retained', 'kept-password', {'admin_user': 'admin', 'admin_password': 'kept-password',
                                           'token': existing['token'], 'host': 'http://192.0.2.9:8070'}, [existing], True, []),
            ('token-missing', 'kept-password', {'admin_user': 'admin', 'admin_password': 'kept-password'}, [existing], True, ['regenerate']),
            ('token-rejected', 'kept-password', {'admin_user': 'admin', 'admin_password': 'kept-password', 'token': 'stale'}, [existing], True, ['regenerate']),
            ('drift', 'operator-password', {'admin_user': 'admin', 'admin_password': 'stale-password'}, [], False, []),
            ('operator-no-record', 'operator-password', {}, [], False, []),
        ]:
            API.password, API.apps, API.writes = actual, [dict(a) for a in apps], []
            API.vault = tmp / (name + '.json')
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'vars': {'instance': 'fixture', 'ansible_host': '192.0.2.9',
                              'app_config': {'app': {'port': 8070, 'data_path': '/opt/fixture/data'}},
                              'gotify_api_url': f'http://127.0.0.1:{server.server_port}',
                              'gotify_default_user': 'admin', 'gotify_default_password': 'admin',
                              'gotify_app_name': 'homelab-infra', 'gotify_vault_item': 'homelab-infra/apps/fixture',
                              'fixture_vault_file': str(API.vault),
                              'homelabinfra_vault': {'apps': {'fixture': stored}}},
                     'tasks': [{'ansible.builtin.include_tasks': str(tmp / 'credentials.yml')},
                               {'ansible.builtin.copy': {'dest': str(tmp / (name + '.token')),
                                                         'content': '{{ gotify_publish_token }}'}}]}]
            file = tmp / 'play.yml'
            file.write_text(yaml.safe_dump(play, sort_keys=False))
            env = dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'), ANSIBLE_NOCOLOR='1')
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: {result.stdout}\n{result.stderr}'
            assert API.writes == writes, f'{name}: {API.writes}'
            assert API.vault.exists() == bool(writes), f'{name}: Vault write mismatch'
            if success:
                token = (tmp / (name + '.token')).read_text()
                assert token == API.apps[0]['token'], name
                if 'regenerate' in writes:
                    assert API.apps[0]['messages'] == 3 and len(API.apps) == 1, f'{name}: application or messages lost'
                    assert token == 'R' + 'z' * 14
                elif 'application' not in writes:  # repeat Deploy: sanitized list, same token
                    assert token == existing['token'], f'{name}: kept application changed'
                if name == 'pending':
                    assert API.password == 'p' * 32, 'pending password was replaced'
                if writes:
                    assert json.loads(API.vault.read_text())['admin_password'] == API.password
                    assert json.loads(API.vault.read_text())['token'] == token
            else:
                assert API.password == actual, f'{name}: refused login changed the password'
            print(f'{name}: PASS')
finally:
    server.shutdown()

# Restore verification against the sanitized list shape.
server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / 'ansible.cfg').write_text('[defaults]\n')
        (tmp / 'vault.yml').write_text(yaml.safe_dump([
            {'name': 'Fixture Vault write', 'ansible.builtin.copy': {
                'dest': '{{ fixture_vault_file }}', 'content': '{{ vault_item_fields | to_json }}'}}]))
        tasks = yaml.safe_load((ROLE / 'tasks/restore-verified.yml').read_text())
        instrument(tasks, tmp)
        (tmp / 'restore-verified.yml').write_text(yaml.safe_dump(tasks, sort_keys=False))
        for name, token, apps, success in [
            ('restore', 'Akeptkeptkeptk', [existing], True),
            ('restore-token-lost', 'Aoldoldoldoldo', [existing], True),
            ('restore-no-app', 'Akeptkeptkeptk', [], False),
        ]:
            API.password, API.apps, API.writes = 'source-password', [dict(a) for a in apps], []
            API.vault = tmp / (name + '.json')
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'vars': {'instance': 'fixture', 'restore_source_instance': 'source',
                              'gotify_api_url': f'http://127.0.0.1:{server.server_port}',
                              'gotify_app_name': 'homelab-infra', 'gotify_vault_item': 'homelab-infra/apps/fixture',
                              'app_config': {'app': {'data_path': '/opt/fixture/data'}},
                              'fixture_vault_file': str(API.vault),
                              'homelabinfra_vault': {'apps': {'source': {
                                  'admin_user': 'admin', 'admin_password': 'source-password', 'token': token}}}},
                     'tasks': [{'ansible.builtin.include_tasks': str(tmp / 'restore-verified.yml')}]}]
            (tmp / 'play.yml').write_text(yaml.safe_dump(play, sort_keys=False))
            env = dict(os.environ, ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'), ANSIBLE_NOCOLOR='1')
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(tmp / 'play.yml')],
                                    capture_output=True, text=True, env=env)
            assert (result.returncode == 0) == success, f'{name}: {result.stdout}\n{result.stderr}'
            assert API.vault.exists() == success, name
            if success:
                assert API.apps[0]['messages'] == existing['messages'], name
                assert json.loads(API.vault.read_text())['token'] == API.apps[0]['token'], name
                assert API.writes == (['regenerate'] if name == 'restore-token-lost' else []), name
            else:
                assert API.writes == [], name
            print(f'{name}: PASS')
finally:
    server.shutdown()

config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/gotify.yml').read_text())['gotify_defaults']
context = {'app_config': config, 'instance': 'fixture', 'ansible_managed': 'fixture',
           'homelabinfra_config': {}}
context['app_config']['app']['data_path'] = '/opt/fixture/data'
compose = yaml.safe_load(Templar(loader=DataLoader(), variables=context).template((ROLE / 'templates/docker-compose.yml.j2').read_text()))
service = compose['services']['gotify']
assert service['ports'] == ['8070:80']
assert service['volumes'] == ['/opt/fixture/data:/app/data']
assert config['hosting']['method'] == 'docker' and config['routing']['identity'] == 'catalog'
for name, shared in [('backup.yml', 'pbs-client-backup.yml'), ('restore.yml', 'restore-swap.yml')]:
    inputs = next(t['vars'] for t in yaml.safe_load((ROLE / 'tasks' / name).read_text())
                  if t.get('ansible.builtin.include_tasks', '').endswith(shared))
    prefix = 'pbs_client' if name == 'backup.yml' else 'recovery_swap'
    assert inputs[prefix + '_stop_services'] == ['{{ app_config.app.service_name }}']
    assert 'data.pxar' in str(inputs[prefix + '_archives'])
print('gotify: compose and shared recovery inputs PASS')
