#!/usr/bin/env python3
"""Regression: fresh AdGuard returns JSON null for rewrite/list, breaking first wiring (#1234)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT


class API(BaseHTTPRequestHandler):
    body = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(self.body).encode())


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as temp:
        play = Path(temp) / 'test.yml'
        play.write_text(yaml.safe_dump([{
            'hosts': 'localhost', 'gather_facts': False,
            'vars': {'_ag_base': f'http://127.0.0.1:{server.server_port}',
                     '_ag_login': {'admin_user': 'fixture', 'admin_password': 'fixture'},
                     'wiring_domain': 'app.example.test'},
            'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/dns/adguard/read.yml')},
                      {'ansible.builtin.assert': {'that': ['_ag_records == []', '_ag_matches == []']}}]}]))
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'))
        for body, success in [(None, True), ([], True), ({}, False), ('bad', False)]:
            API.body = body
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)],
                                    env=env, capture_output=True, text=True)
            assert (result.returncode == 0) == success, result.stdout + result.stderr
finally:
    server.shutdown()
print('AdGuard null/empty rewrites accepted; malformed responses rejected: PASS')
