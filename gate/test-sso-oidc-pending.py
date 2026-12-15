#!/usr/bin/env python3
"""Run Authentik's real wire.yml (oidc) through the SSO dispatcher against two fake APIs.

Guards against: the next provider's independently generated OIDC client replacing the
current provider's exported facts or canonical Vaultwarden item while sso still selects the
current provider. Needs the Ansible venv.
"""
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit, parse_qs

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'


def fake_authentik(tag):
    state = {'providers': {}, 'apps': {}}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, status=200):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self, method):
            url = urlsplit(self.path)
            parts = [p for p in url.path.split('/') if p][2:]  # drop api/v3
            query = parse_qs(url.query)
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            if parts[:2] == ['providers', 'oauth2']:
                if len(parts) == 2 and method == 'GET':
                    return self.reply({'results': [p for p in state['providers'].values()
                                                   if p['name'] in query.get('name', [p['name']])]})
                if len(parts) == 2:
                    provider = body | {'pk': len(state['providers']) + 1, 'client_id': tag + '-id',
                                       'client_secret': tag + '-secret'}
                    state['providers'][provider['pk']] = provider
                    return self.reply(provider, 201)
                provider = state['providers'][int(parts[2])]
                provider.update(body if method == 'PATCH' else {})
                return self.reply(provider)
            if parts[:2] == ['core', 'applications']:
                if len(parts) == 2 and method == 'GET':
                    return self.reply({'results': list(state['apps'].values())})
                if len(parts) == 2:
                    state['apps'][body['slug']] = body | {'pk': 'app-' + body['slug']}
                    return self.reply(state['apps'][body['slug']], 201)
                app = state['apps'][parts[2]]
                app.update(body if method == 'PATCH' else {})
                return self.reply(app)
            if parts[:2] == ['flows', 'instances'] or parts[:2] == ['core', 'groups'] or parts[:2] == ['core', 'users']:
                return self.reply({'results': [{'pk': 'x1', 'username': 'x'}]}) if method == 'GET' else self.reply({'pk': 'x1'}, 201)
            if parts[:2] == ['crypto', 'certificatekeypairs']:
                return self.reply({'results': []})
            return self.reply({'results': []}) if method == 'GET' else self.reply({'pk': 'b1'}, 201)

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

        def do_PATCH(self):
            self.handle_any('PATCH')

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


old, new = fake_authentik('old'), fake_authentik('new')
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    shutil.copytree(ROOT / 'ansible', work / 'ansible', symlinks=True)
    # Record what Vaultwarden would store instead of calling it.
    (work / 'ansible/tasks/bitwarden/upsert-item.yml').write_text(yaml.safe_dump([{
        'ansible.builtin.set_fact': {'vault': "{{ vault | combine({vault_item_name: vault_item_fields}) }}"}}]))
    infra = {'domain': 'example.test', 'sso': {
        'provider': 'authentik', 'instance': 'ak-a', 'host': f'http://127.0.0.1:{old.server_port}', 'token': 'old-token',
        'next': {'provider': 'authentik', 'instance': 'ak-b', 'host': f'http://127.0.0.1:{new.server_port}', 'token': 'new-token'}}}
    playbook = work / 'play.yml'
    playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': {
        'homelabinfra_no_log': False, 'vault': {}}, 'tasks': [
        # Production loads the registry at runtime; play vars mask static imports
        # beneath the provider path and cannot exercise that include failure.
        {'ansible.builtin.set_fact': {'homelabinfra_infra': infra}},
        {'ansible.builtin.include_tasks': str(work / 'ansible/tasks/wiring/app.yml'), 'vars': {
            'wiring_app_name': 'grafana', 'wiring_identity_mode': 'oidc', 'wiring_domain': 'grafana.example.test',
            'wiring_upstream_host': '192.0.2.25', 'wiring_upstream_port': 3000, 'wiring_skip_reverse_proxy': True,
            'wiring_skip_monitoring': True, 'wiring_skip_dns': True}},
        {'ansible.builtin.assert': {'that': [
            "authentik_oidc_client_id == 'old-id' and authentik_oidc_client_secret == 'old-secret'",
            "vault['homelab-infra/apps/grafana'].oidc_client_id == 'old-id'",
            "vault['homelab-infra/apps/grafana'].oidc_client_secret == 'old-secret'",
            "vault['homelab-infra/apps/grafana-sso-next'].oidc_client_id == 'new-id'",
            "vault | length == 2"]}}]}]))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                            env={**os.environ, 'ANSIBLE_CONFIG': str(work / 'ansible/ansible.cfg')},
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
print('ok the next provider\'s OIDC client stays in its own item and the current client is exported')
