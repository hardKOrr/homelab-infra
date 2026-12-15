#!/usr/bin/env python3
"""Build the Caddy forward-auth route from a fake SSO provider's forward-auth.yml.

Guards against: a reverse-proxy provider naming a particular SSO provider's paths or
headers instead of reading the `sso_forward_auth` fact. Needs the Ansible venv.
"""
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
COPY = ['X-Fake-User', 'X-Fake-Team']
DELETE = COPY + ['X-Fake-Token']


class FakeCaddy(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith('/id/'):
            found = [r for r in self.server.routes if r.get('@id') == self.path[4:]]
            return self.reply(200, found[0]) if found else self.reply(404, {})
        return self.reply(200, self.server.routes)

    def do_POST(self):
        self.server.routes.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        self.reply(200, {})


server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeCaddy)
server.routes = []
threading.Thread(target=server.serve_forever, daemon=True).start()

with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    shutil.copytree(ROOT / 'ansible', work / 'ansible', symlinks=True)
    fake = work / 'ansible/tasks/providers/sso/fakesso'
    fake.mkdir()
    (fake / 'provider.yml').write_text('app: none\n')
    (fake / 'forward-auth.yml').write_text(yaml.safe_dump([{'ansible.builtin.set_fact': {
        'sso_forward_auth': {
            'upstream': 'https://sso.example.test',
            'verify_path': {'caddy': '/fake/verify', 'nginx': '/fake/verify'},
            'passthrough_paths': ['/fake-sso', '/fake-callback'],
            'signin_path': '/fake-sso/start',
            'copy_headers': {'caddy': COPY, 'nginx': COPY},
            'delete_headers': DELETE}}}]))
    playbook = work / 'play.yml'
    playbook.write_text(yaml.safe_dump([{
        'hosts': 'localhost', 'gather_facts': False, 'tasks': [
            {'ansible.builtin.set_fact': {'homelabinfra_infra': {
                'domain': 'example.test',
                'reverse_proxy': {'provider': 'caddy', 'host': 'http://127.0.0.1',
                                  'port': server.server_port, 'internal_cidrs': ['192.0.2.0/24']},
                'sso': {'provider': 'fakesso', 'host': 'https://unused.example.test'}}}},
            {'ansible.builtin.include_tasks': 'ansible/tasks/providers/reverse_proxy/caddy/wire.yml',
             'vars': {'wiring_app_name': 'sonarr', 'wiring_upstream_host': '192.0.2.30',
                      'wiring_upstream_port': 8989, 'wiring_domain': 'sonarr.example.test',
                      'wiring_identity_mode': 'forward_auth'}}]}]))
    result = subprocess.run(
        [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)], cwd=work,
        env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'), 'ANSIBLE_NOCOLOR': '1'},
        capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1500:]

assert len(server.routes) == 1, server.routes
handle = server.routes[0]['handle']
assert handle[0] == {'handler': 'headers', 'request': {'delete': DELETE}}, handle[0]
routes = handle[1]['routes']
tls = {'transport': {'protocol': 'http', 'tls': {'insecure_skip_verify': True}}}
assert routes[0]['match'] == [{'path': ['/fake-sso/*', '/fake-callback/*']}], routes[0]
assert routes[0]['handle'] == [{'handler': 'reverse_proxy', 'upstreams': [{'dial': 'sso.example.test'}]} | tls]
verify = routes[1]['handle'][0]
assert verify['upstreams'] == [{'dial': 'sso.example.test'}] and verify['rewrite']['uri'] == '/fake/verify', verify
copied = verify['handle_response'][0]['routes']
assert [r['handle'][0]['request']['set'] for r in copied] == [
    {h: ['{http.reverse_proxy.header.' + h + '}']} for h in COPY], copied
rendered = json.dumps(server.routes)
assert 'authentik' not in rendered.lower(), rendered
print('sso-forward-auth: the Caddy route comes from the SSO provider fact')
