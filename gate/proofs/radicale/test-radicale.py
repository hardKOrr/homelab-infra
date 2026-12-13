#!/usr/bin/env python3
"""Execute Radicale credential decisions and bcrypt file convergence without Vault I/O."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'gate/repo_root.py').exists()) / 'gate'))
from repo_root import ROOT

ROLE = ROOT / 'ansible/roles/radicale'

def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    env = dict(os.environ, ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'), ANSIBLE_STDOUT_CALLBACK='default')
    def run(tasks, variables):
        play = tmp / 'play.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                        'vars': {**variables, 'ansible_python_interpreter': sys.executable}, 'tasks': tasks}], sort_keys=False))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(play)], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    # Only replace the external Vault and masking boundary; run the actual password decisions.
    tasks = load('user.yml')
    for task in tasks:
        include = task.pop('ansible.builtin.include_tasks', '')
        if include.endswith('register-secret.yml'):
            task['ansible.builtin.set_fact'] = {'fixture_masked': True}
        elif include.endswith('upsert-item.yml'):
            task['ansible.builtin.copy'] = {'dest': str(tmp / 'vault.json'), 'content': '{{ vault_item_fields | to_json }}', 'mode': '0600'}
    variables = {'radicale_user': 'owner', 'instance': 'fixture', 'homelabinfra_vault': {'apps': {}}}
    run(tasks, variables)
    saved = json.loads((tmp / 'vault.json').read_text())
    assert len(saved['owner']) == 32
    (tmp / 'vault.json').unlink()
    variables['homelabinfra_vault']['apps']['fixture'] = saved
    run(tasks, variables)
    assert not (tmp / 'vault.json').exists(), 'retained password must not be rewritten'

    # Execute the production password-file tasks; ownership is fixture-local only.
    main = load('main.yml')
    names = ['Initialize a missing password file', 'Read the existing password file', 'Remove departed logins only', 'Converge bcrypt logins']
    file_tasks = [t for t in main if any(t['name'].endswith(n) for n in names)]
    for task in file_tasks:
        module = task.get('community.general.htpasswd', task.get('ansible.builtin.copy', {}))
        if 'owner' in module:
            module['owner'], module['group'] = str(os.getuid()), str(os.getgid())
    (tmp / 'auth').mkdir()
    data = tmp / 'data/collections/departed'
    data.mkdir(parents=True)
    (data / 'contact.vcf').write_text('retained contact')
    variables = {'radicale_project_dir': str(tmp), 'app_config': {'app': {'users': ['owner', 'departed']}},
                 '_radicale_passwords': {'owner': saved['owner'], 'departed': 'fixture-password'}}
    run(file_tasks, variables)
    before = (tmp / 'auth/users').read_bytes()
    assert all(line.split(b':')[1].startswith(b'$2') for line in before.splitlines())
    result = run(file_tasks, variables)
    assert 'changed=0' in result and (tmp / 'auth/users').read_bytes() == before
    variables['app_config']['app']['users'] = ['owner']
    run(file_tasks, variables)
    assert (tmp / 'auth/users').read_bytes() == before.splitlines(keepends=True)[0]
    assert (data / 'contact.vcf').read_text() == 'retained contact'
    if '--docker' in sys.argv:
        from ansible.parsing.dataloader import DataLoader
        from ansible.template import Templar
        config = Templar(loader=DataLoader(), variables={'ansible_managed': 'fixture'}).template(
            (ROLE / 'templates/config.j2').read_text())
        (tmp / 'config').write_text(config)
        (tmp / 'config').chmod(0o644)
        (tmp / 'auth/users').chmod(0o644)
        (tmp / 'auth').chmod(0o755)
        (tmp / 'data').chmod(0o777)
        (tmp / 'data/collections').chmod(0o777)
        canary = Templar(loader=DataLoader(), variables={
            'drill_app_url': 'http://127.0.0.1:5232',
            'homelabinfra_vault': {'apps': {'fixture': saved}}, 'instance': 'fixture',
            'drill_canary_id': 'fixture', 'drill_canary_action': 'create',
        }).template((ROLE / 'templates/drill-canary.py.j2').read_text())
        code = r"""
import base64
import io
import radicale.app
import radicale.config
application = radicale.app.Application(radicale.config.load([('/config/config', False)]))
def request(password=None):
    env = {'REQUEST_METHOD': 'PROPFIND', 'PATH_INFO': '/owner/', 'SCRIPT_NAME': '',
           'SERVER_NAME': 'localhost', 'SERVER_PORT': '5232', 'SERVER_PROTOCOL': 'HTTP/1.1',
           'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(b''), 'CONTENT_LENGTH': '0',
           'HTTP_DEPTH': '1'}
    from wsgiref.util import setup_testing_defaults
    setup_testing_defaults(env)
    if password is not None:
        env['HTTP_AUTHORIZATION'] = 'Basic ' + base64.b64encode(('owner:' + password).encode()).decode()
    statuses = []
    body = b''.join(application(env, lambda status, headers: statuses.append(status)))
    return int(statuses[0].split()[0]), body
password = __import__('json').loads(__import__('sys').stdin.read())['owner']
assert request()[0] == 401
assert request('wrong-password')[0] == 401
status, body = request(password)
assert status == 207 and b'/owner/' in body, (status, body)
print('radicale image: anonymous and invalid login 401; authenticated PROPFIND 207 PASS')
# Run the shipped DAV canary against a real server, including loss and exact recovery.
import shutil
import threading
from wsgiref.simple_server import make_server, WSGIRequestHandler
class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass
server = make_server('127.0.0.1', 5232, application, handler_class=QuietHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
canary = CANARY_SOURCE
exec(canary, {})
shutil.copytree('/data/collections', '/data/backup')
shutil.rmtree('/data/collections')
server.set_app(radicale.app.Application(radicale.config.load([('/config/config', False)])))
exec(canary.replace("action = \"create\"", "action = \"fresh\""), {})
shutil.rmtree('/data/collections')
shutil.copytree('/data/backup', '/data/collections')
server.set_app(radicale.app.Application(radicale.config.load([('/config/config', False)])))
verify = canary.replace("action = \"create\"", "action = \"verify\"")
exec(verify, {})
contact = next(__import__('pathlib').Path('/data/collections').rglob('contact.vcf'))
original = contact.read_bytes()
contact.write_bytes(original.replace(b'Recovery Contact', b'Changed Contact'))
try:
    exec(verify, {})
except AssertionError:
    pass
else:
    raise AssertionError('Canary accepted changed restored data')
contact.write_bytes(original)
exec(verify.replace('final = False', 'final = True'), {})
server.shutdown()
print('DAV canary: fresh absence, exact recovery, corruption refusal and cleanup PASS')
"""
        code = code.replace("CANARY_SOURCE", repr(canary))
        image = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/radicale.yml').read_text())['radicale_defaults']['app']['image']
        result = subprocess.run(['docker', 'run', '--rm', '-i', '--label',
                                 'ao.session=' + os.environ.get('AO_SESSION_ID', 'radicale-proof'),
                                 '--user', '2999:2999', '--entrypoint', '/venv/bin/python',
                                 '-v', str(tmp / 'config') + ':/config/config:ro',
                                 '-v', str(tmp / 'auth') + ':/auth:ro',
                                 '--tmpfs', '/data:uid=2999,gid=2999,mode=0750', image, '-c', code],
                                input=json.dumps(saved), text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        print(result.stdout.strip())
    variables['_radicale_passwords']['owner'] = 'changed-fixture-password'
    run(file_tasks, variables)
    assert (tmp / 'auth/users').read_bytes() != before.splitlines(keepends=True)[0]
    variables['app_config']['app']['users'] = []
    run(file_tasks, variables)
    assert (tmp / 'auth/users').read_bytes() == b''
    result = run(file_tasks, variables)
    assert 'changed=0' in result
print('radicale: generation, retention, bcrypt reuse, password change and removal PASS')
