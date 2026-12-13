#!/usr/bin/env python3
"""Execute the Mealie recovery hook against an API fixture, including corrupt recovery."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from jinja2 import Environment

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT


class API(BaseHTTPRequestHandler):
    recipes = {}
    default_accepted = False

    def log_message(self, *args):
        pass

    def request(self):
        size = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(size).decode()
        data = parse_qs(raw) if self.path.endswith('/token') else json.loads(raw or '{}')
        status, result = 200, None
        if self.path.endswith('/token'):
            if data['password'] == ['MyPassword'] and not self.default_accepted:
                status = 401
            else:
                result = {'access_token': 'fixture'}
        elif self.command == 'POST':
            result = data['name']
            self.recipes[result] = {'id': result, 'name': result}
        else:
            slug = self.path.rsplit('/', 1)[-1]
            if slug not in self.recipes:
                status = 404
            elif self.command == 'PATCH':
                self.recipes[slug].update(data)
                result = self.recipes[slug]
            elif self.command == 'DELETE':
                del self.recipes[slug]
            else:
                result = self.recipes[slug]
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    do_GET = do_POST = do_PATCH = do_DELETE = request


server = ThreadingHTTPServer(('127.0.0.1', 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
env = Environment()
env.filters['to_json'] = json.dumps
env.filters['bool'] = bool
template = env.from_string((ROOT / 'ansible/roles/mealie/templates/drill-canary.py.j2').read_text())
import uuid
run_id = 'fixture-' + uuid.uuid4().hex[:12]
snapshot = Path('/tmp/lab-drill-mealie-' + run_id + '.json')


def run(action, ok=True, final=False):
    code = template.render(drill_app_url=f'http://127.0.0.1:{server.server_port}',
                           homelabinfra_vault={'apps': {'fixture': {'admin_user': 'admin',
                                                                  'admin_password': 'secure'}}},
                           instance='fixture', drill_canary_action=action,
                           drill_canary_id=run_id, drill_final=final, drill_app_headers={})
    result = subprocess.run([sys.executable, '-'], input=code, text=True, capture_output=True)
    assert (result.returncode == 0) == ok, result.stderr


try:
    run('create')
    saved = copy.deepcopy(API.recipes)
    run('verify')
    API.recipes = {}
    run('fresh')
    run('verify', ok=False)
    API.recipes = copy.deepcopy(saved)
    next(iter(API.recipes.values()))['description'] = 'corrupt'
    run('verify', ok=False)
    API.recipes = saved
    API.default_accepted = True
    run('verify', ok=False)
    API.default_accepted = False
    run('verify', final=True)
    assert not API.recipes and not snapshot.exists()
    print('PASS: exact recovery, fresh absence, missing/corrupt refusal, default-login refusal, cleanup')
finally:
    snapshot.unlink(missing_ok=True)
    server.shutdown()
