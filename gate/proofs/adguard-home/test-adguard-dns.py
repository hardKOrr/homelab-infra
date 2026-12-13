#!/usr/bin/env python3
"""Run AdGuard DNS tasks against authenticated rewrite HTTP endpoints, without the lab."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

PROVIDER = ROOT / 'ansible/tasks/providers/dns/adguard'
DOMAIN = 'app.example.test'
SIBLING = {'domain': 'sibling.example.test', 'answer': '192.0.2.90'}
WANTED = {'domain': DOMAIN, 'answer': '192.0.2.8'}


class API(BaseHTTPRequestHandler):
    records = []
    writes = 0
    broken = False
    reject_add = False
    events = []

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def authorized(self):
        auth = 'Basic ' + base64.b64encode(b'fixture-admin:fixture-password').decode()
        if self.headers.get('Authorization') != auth:
            self.reply(401, {})
            return False
        return True

    def do_GET(self):
        if self.authorized():
            assert self.path == '/control/rewrite/list'
            self.reply(503 if API.broken else 200, {} if API.broken else (API.records or None))

    def do_POST(self):
        if not self.authorized():
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert set(body) == {'domain', 'answer'}
        assert body['domain'] in (DOMAIN, 'old.example.test', 'older.example.test')
        API.events.append(self.path.rsplit('/', 1)[-1])
        if self.path == '/control/rewrite/add':
            if API.reject_add:
                self.reply(503, {})
                return
            API.records.append(body)
        elif self.path == '/control/rewrite/delete':
            API.records = [entry for entry in API.records if entry != body]
        else:
            raise AssertionError(self.path)
        API.writes += 1
        self.reply(200, {})


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        cfg = tmp / 'config'
        (cfg / 'apps').mkdir(parents=True)
        (cfg / 'apps/resolver.yml').write_text(yaml.safe_dump({'app': {'port': server.server_port}}))
        env = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'),
               'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
        login = {'admin_user': 'fixture-admin', 'admin_password': 'fixture-password'}

        def run(operation, endpoint, expected=None, success=True, extra=None):
            tasks = [{'ansible.builtin.include_tasks': str(PROVIDER / (operation + '.yml'))}]
            if expected is not None:
                tasks.append({'ansible.builtin.assert': {'that': [
                    f'_cw_counts.dns == {expected}', '_cw_counts.proxy == 7']}})
            variables = {'homelabinfra_infra': {'dns': endpoint, 'reverse_proxy': {'host': 'https://192.0.2.8:443'}},
                         'homelabinfra_vault': {'apps': {'resolver': login}},
                         'wiring_domain': DOMAIN, 'wiring_app_name': 'app',
                         'wiring_upstream_host': '192.0.2.7', '_cw_counts': {'proxy': 7},
                         '_luv_config_dir': str(cfg), '_luv_vars_file': str(ROOT / 'ansible/vars/main.yml')}
            variables.update(extra or {})
            play = tmp / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                             'vars': variables, 'tasks': tasks}]))
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)],
                                    env=env, capture_output=True, text=True)
            assert (result.returncode == 0) == success, result.stdout + result.stderr
            return result.stdout

        external = {'provider': 'adguard', 'host': f'127.0.0.1:{server.server_port}', **login}
        API.records = []
        run('count', external, 0)
        run('unwire', external)
        run('wire', external)
        assert API.records == [WANTED]
        API.writes = 0
        API.records = [SIBLING.copy()]
        run('wire', external)
        assert API.records == [SIBLING, WANTED] and API.writes == 1
        run('wire', external)
        assert API.writes == 1, 'unchanged answer must issue no writes'
        run('count', external, 1)
        API.records += [{'domain': DOMAIN, 'answer': '192.0.2.99'}]
        run('count', external, 2)
        run('wire', external)
        assert API.records == [SIBLING, WANTED]
        API.events = []
        API.reject_add = True
        run('wire', external, success=False, extra={'wiring_ip': '192.0.2.10'})
        assert API.records == [SIBLING, WANTED], 'failed add must preserve working rewrites'
        assert API.events == ['add'], 'delete must never precede a successful add'
        API.reject_add = False
        API.events = []
        run('wire', external, extra={'wiring_ip': '192.0.2.10'})
        assert API.events == ['add', 'delete'], 'publish before withdrawing the old answer'
        run('count', external, 1)
        assert API.records == [SIBLING, {'domain': DOMAIN, 'answer': '192.0.2.10'}]
        run('wire', external, extra={'homelabinfra_infra': {'dns': external}, 'wiring_upstream_host': '192.0.2.7'})
        assert API.records == [SIBLING, {'domain': DOMAIN, 'answer': '192.0.2.7'}]
        run('unwire', external)
        assert API.records == [SIBLING]
        before = API.writes
        run('unwire', external)
        run('count', external, 0)
        assert API.writes == before
        # Only this app's Caddy previous names at the same target may be withdrawn.
        prior = {'domain': 'old.example.test', 'answer': WANTED['answer']}
        older = {'domain': 'older.example.test', 'answer': WANTED['answer']}
        foreign_answer = {'domain': prior['domain'], 'answer': '192.0.2.99'}
        rename_vars = {
            'homelabinfra_infra': {'dns': external, 'reverse_proxy': {
                'provider': 'caddy', 'host': WANTED['answer']}},
            'wiring_previous_domains_by_app': {'app': [prior['domain'], older['domain'], DOMAIN],
                                               'other-app': [SIBLING['domain']]}}
        API.records = [SIBLING.copy(), prior.copy(), older.copy(), foreign_answer.copy()]
        API.events = []
        API.reject_add = True
        run('wire', external, success=False, extra=rename_vars)
        assert API.events == ['add']
        assert API.records == [SIBLING, prior, older, foreign_answer]
        API.reject_add = False
        API.events = []
        run('wire', external, extra=rename_vars)
        assert API.events == ['add', 'delete', 'delete']
        assert API.records == [SIBLING, foreign_answer, WANTED]
        run('count', external, 1)
        before = API.writes
        run('wire', external, extra=rename_vars)
        assert API.writes == before, 'repeat rename must not mutate rewrites'
        # A previous-name map alone grants no authority without the Caddy provider.
        API.records.append(prior.copy())
        run('wire', external, extra={'wiring_previous_domains_by_app': {'app': [prior['domain']]}})
        assert API.records == [SIBLING, foreign_answer, WANTED, prior]
        run('unwire', external)
        assert API.records == [SIBLING, foreign_answer, prior]
        API.records = [SIBLING.copy()]
        # An instance always selects its own login, even if endpoint credentials differ.
        managed = {'provider': 'adguard', 'instance': 'resolver', 'host': '127.0.0.1',
                   'admin_user': 'wrong', 'admin_password': 'wrong'}
        run('wire', managed)
        assert API.records == [SIBLING, WANTED]
        run('count', managed, 1)
        API.records.append(WANTED.copy())
        before = API.writes
        run('wire', managed, success=False)
        assert API.writes == before, 'never delete duplicate copies of the wanted pair'
        run('count', managed, 2)
        run('unwire', managed)
        before = API.writes
        bad = {**external, 'admin_password': 'rejected'}
        run('wire', bad, success=False)
        run('unwire', bad, success=False)
        run('count', bad, -1)
        run('count', managed, -1, extra={'homelabinfra_vault': {'apps': {}}})
        API.broken = True
        run('count', external, -1)
        run('wire', external, success=False)
        assert API.writes == before and API.records == [SIBLING]
        # Existing Doctor endpoint guards apply to the newly discovered provider.
        fixture = next(ROOT.glob('gate/**/multi-estate/infrastructure.yml')).parent
        for pending in (False, True):
            for endpoint in ({'provider': 'adguard'}, {'provider': 'adguard', 'instance': 'resolver'},
                             {'provider': 'adguard', 'host': '192.0.2.9'}):
                doctor_cfg = tmp / 'doctor'
                shutil.copytree(fixture, doctor_cfg, dirs_exist_ok=True)
                path = doctor_cfg / 'infrastructure.yml'
                infra = yaml.safe_load(path.read_text())
                if pending:
                    infra.setdefault('dns', {}).update({'provider': 'opnsense', 'host': '192.0.2.1', 'next': endpoint})
                else:
                    infra['dns'] = endpoint
                path.write_text(yaml.safe_dump(infra))
                result = subprocess.run(['python3', str(ROOT / 'ansible/scripts/config_doctor.py'), str(doctor_cfg), str(ROOT)],
                                        capture_output=True, text=True)
                assert (result.returncode == 0) == (len(endpoint) > 1), result.stdout + result.stderr
finally:
    server.shutdown()
    server.server_close()
print('AdGuard DNS create/replace/no-op/duplicates/count/delete, credential isolation and Doctor endpoints passed')
