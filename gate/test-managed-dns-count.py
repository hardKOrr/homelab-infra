#!/usr/bin/env python3
"""Regression: check-wiring bypassed the DNS dispatcher for managed AdGuard (#1234)."""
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT


class API(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        API.calls += 1
        assert self.path == '/control/rewrite/list'
        assert self.headers['Authorization'] == 'Basic ' + base64.b64encode(b'admin:fixture').decode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps([{'domain': 'app.example.test', 'answer': '192.0.2.8'}]).encode())


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        (tmp / 'apps').mkdir()
        (tmp / 'apps/resolver.yml').write_text(yaml.safe_dump({'app': {'port': server.server_port}}))
        endpoint = {'provider': 'adguard', 'instance': 'resolver',
                    'next': {'provider': 'adguard', 'host': '127.0.0.1:1'}}
        variables = {'homelabinfra_infra': {'dns': endpoint},
                     'homelabinfra_vault': {'apps': {'resolver': {'admin_user': 'admin', 'admin_password': 'fixture'}}},
                     'homelabinfra_proxmox_inventory_complete': True,
                     '_luv_config_dir': temp, '_luv_vars_file': str(ROOT / 'ansible/vars/main.yml'),
                     'wiring_domain': 'app.example.test', 'wiring_app_name': 'app'}
        for mode, expected in [('managed', 1), ('missing', -1), ('removed', 0)]:
            extra = {} if mode == 'managed' else ({'homelabinfra_vault': {'apps': {}}} if mode == 'missing'
                                                else {'wiring_app_name': 'resolver', 'wiring_removed': True})
            tasks = [{'ansible.builtin.add_host': {
                'name': 'resolver-fixture', 'groups': ['lab_managed', 'lab_app_resolver'],
                'ansible_host': '127.0.0.1', 'proxmox_tags_parsed': ['_+lab', '_resolver'],
                'proxmox_vmid': 123, 'proxmox_node': 'fixture', 'proxmox_vmtype': 'qemu'}},
                {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/maintenance/count-wiring.yml')},
                {'ansible.builtin.assert': {'that': [f'_cw_counts.dns == {expected}',
                    '_cw_counts.route == 0', 'homelabinfra_infra.dns.next == original_dns.next', 'homelabinfra_infra.dns.instance == original_dns.instance']}}]
            play = tmp / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': {**variables, **extra, 'original_dns': endpoint}, 'tasks': tasks}]))
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)],
                env=dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg')),
                capture_output=True, text=True)
            assert result.returncode == 0, result.stdout + result.stderr
        assert API.calls == 1, 'Pending and removed endpoints must not be queried'
finally:
    server.shutdown()
print('Managed DNS count resolves inventory, isolates current, preserves registry and reports unknown/removed: PASS')
