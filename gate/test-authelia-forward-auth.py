#!/usr/bin/env python3
"""Build the Caddy forward-auth route from the real authelia provider's forward-auth.yml.

Guards against: a route that sends the verify request anywhere but Authelia's forward-auth
endpoint, copies other than the four Remote-* identity headers from its answer, or lets a
client-sent Remote-* header through to the app. Needs the Ansible venv.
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
REMOTE = ['Remote-User', 'Remote-Groups', 'Remote-Email', 'Remote-Name']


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
    playbook = work / 'play.yml'
    playbook.write_text(yaml.safe_dump([{
        'hosts': 'localhost', 'gather_facts': False, 'tasks': [
            {'ansible.builtin.set_fact': {'homelabinfra_infra': {
                'domain': 'example.test',
                'reverse_proxy': {'provider': 'caddy', 'host': 'http://127.0.0.1',
                                  'port': server.server_port, 'internal_cidrs': ['192.0.2.0/24']},
                'sso': {'provider': 'authelia', 'host': 'http://192.0.2.9:9091', 'portal': 'authelia.example.test'}}}},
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
assert handle[0] == {'handler': 'headers', 'request': {'delete': REMOTE}}, handle[0]
routes = handle[1]['routes']
assert len(routes) == 1 and 'match' not in routes[0], 'no path may bypass the verify step: %s' % routes
verify = routes[0]['handle'][0]
assert verify['upstreams'] == [{'dial': '192.0.2.9:9091'}], verify
assert verify['rewrite'] == {'method': 'GET', 'uri': '/api/authz/forward-auth'}, verify
copied = verify['handle_response'][0]['routes']
assert [r['handle'][0]['request']['set'] for r in copied] == [
    {h: ['{http.reverse_proxy.header.' + h + '}']} for h in REMOTE], copied
assert routes[0]['handle'][1]['handler'] == 'reverse_proxy', 'the app is reached after the verify step'
print('authelia-forward-auth: the Caddy route verifies against Authelia and removes client Remote-* headers')
