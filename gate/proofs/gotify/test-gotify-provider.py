#!/usr/bin/env python3
"""Run the gotify notifications provider's publish.yml and guest-command.yml against a fake Gotify API.

Covers each priority in the seam's mapping (min 0, low 2, default 5, high 8, max 10), the
recorded token, an undelivered publish (Gotify refuses the token), nothing recorded yet,
and the three consumer files' shape.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

PROVIDER = ROOT / 'ansible/tasks/providers/notifications/gotify'
TOKEN = 'Atokentokentok1'
MAPPING = {'min': 0, 'low': 2, 'default': 5, 'high': 8, 'max': 10}


class API(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length).decode()
        ctype = self.headers.get('Content-Type', '')
        if ctype.startswith('application/json'):
            body = json.loads(raw)
        else:
            from urllib.parse import parse_qs
            body = {k: v[0] for k, v in parse_qs(raw).items()}
        ok = self.path == '/message' and self.headers.get('X-Gotify-Key') == TOKEN
        malformed = ctype.startswith('application/json') and type(body.get('priority')) is not int
        if ok and not malformed:
            API.received.append({k: str(v) for k, v in body.items()})
        self.send_response(401 if not ok else 400 if malformed else 200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{}')


def play(tmp, name, tasks, infra):
    file = tmp / (name + '.yml')
    file.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                     'vars': {'homelabinfra_infra': infra, 'homelabinfra_no_log': False},
                                     'tasks': tasks}], sort_keys=False))
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'))
    return subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
host = f'http://127.0.0.1:{server.server_port}'
try:
    assert (PROVIDER / 'provider.yml').read_text().strip() == 'app: gotify'
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / 'ansible.cfg').write_text('[defaults]\n')
        infra = {'notifications': {'host': host, 'provider': 'gotify', 'instance': 'gotify', 'token': TOKEN}}

        def publish(name, infra, priority=None):
            vars_ = {'notify_title': 'T itle', 'notify_message': 'a "quoted" msg'}
            if priority:
                vars_['notify_priority'] = priority
            tasks = [{'ansible.builtin.include_tasks': str(PROVIDER / 'publish.yml'), 'vars': vars_},
                     {'ansible.builtin.copy': {'dest': str(tmp / (name + '.out')),
                                               'content': '{{ [notify_attempted, notify_delivered, notify_detail] | to_json }}'}}]
            result = play(tmp, name, tasks, infra)
            assert result.returncode == 0, f'{name}: {result.stdout}\n{result.stderr}'
            return json.loads((tmp / (name + '.out')).read_text())

        for priority, number in [(None, 5)] + list(MAPPING.items()):
            API.received.clear()
            assert publish('pub-' + str(priority), infra, priority) == [True, True, '200'], priority
            assert API.received[0] == {'title': 'T itle', 'message': 'a "quoted" msg', 'priority': str(number)}, (priority, API.received)

        # Gotify refuses the token: reported as not delivered, play still succeeds.
        bad = {'notifications': dict(infra['notifications'], token='wrong')}
        assert publish('refused', bad) == [True, False, '401']
        # Nothing recorded yet: not attempted.
        assert publish('empty', {}) == [False, False, '']
        assert publish('no-token', {'notifications': {'host': host}}) == [False, False, '']

        # guest-command.yml: run the rendered script for every priority and an undelivered one.
        def command(name, infra):
            tasks = [{'ansible.builtin.include_tasks': str(PROVIDER / 'guest-command.yml')},
                     {'ansible.builtin.copy': {'dest': str(tmp / (name + '.sh')), 'content': '{{ notify_guest_command }}'}}]
            result = play(tmp, name, tasks, infra)
            assert result.returncode == 0, f'{name}: {result.stdout}\n{result.stderr}'
            return (tmp / (name + '.sh')).read_text()

        script = command('guest', infra)
        for priority, number in MAPPING.items():
            API.received.clear()
            run = subprocess.run(['sh', '-c', script, 'lab-notify', 'Title x', "it's a message", priority], capture_output=True, text=True)
            assert run.returncode == 0, run.stderr
            assert API.received == [{'title': 'Title x', 'message': "it's a message", 'priority': str(number)}], (priority, API.received)
        API.received.clear()
        run = subprocess.run(['sh', '-c', script, 'lab-notify', 'Title x', 'm'], capture_output=True, text=True)
        assert run.returncode == 0 and API.received[0]['priority'] == '5'
        refused = subprocess.run(['sh', '-c', command('guest-bad', bad), 'lab-notify', 't', 'm', 'high'], capture_output=True, text=True)
        assert refused.returncode != 0
        assert command('guest-empty', {}).strip() == ''

        # Consumer files.
        def consumer(name, fact):
            tasks = [{'ansible.builtin.include_tasks': str(PROVIDER / (name + '.yml'))},
                     {'ansible.builtin.copy': {'dest': str(tmp / (name + '.json')), 'content': '{{ %s | to_json }}' % fact}}]
            result = play(tmp, 'c-' + name, tasks, infra)
            assert result.returncode == 0, f'{name}: {result.stdout}\n{result.stderr}'
            return json.loads((tmp / (name + '.json')).read_text())

        kuma = consumer('uptime-kuma', 'notify_kuma_settings')
        assert kuma['type'] == 'gotify' and kuma['gotifyapplicationToken'] == TOKEN and kuma['gotifyserverurl'] == host
        pbs = consumer('pbs', 'notify_pbs_target')
        assert pbs['name'] == 'gotify' and pbs['url'] == host + '/message'
        assert pbs['authorization'] == 'Bearer ' + TOKEN and pbs['headers'] == {'Content-Type': 'application/json'}
        assert 'json title' in __import__('base64').b64decode(pbs['body_b64']).decode()
        assert consumer('watchtower', 'notify_watchtower_url') == f'gotify://127.0.0.1:{server.server_port}/{TOKEN}?disabletls=yes'
finally:
    server.shutdown()
print('ok')
