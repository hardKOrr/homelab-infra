#!/usr/bin/env python3
"""Regression for #1181: host Watchtower prevented last-app guest destruction.

Execute Remove's container query, refusal and destroy dispatch against a local Docker
stub. The existing owned-guest suites cover the Proxmox operations behind that dispatch.
"""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
source = yaml.safe_load((ROOT / 'ansible/tasks/removal/stop-app.yml').read_text())
start = next(i for i, task in enumerate(source)
             if task.get('register') == '_rm_remaining_containers')
tasks = copy.deepcopy(source[start:])
for task in tasks:
    if 'ansible.builtin.include_tasks' in task:
        target = task.pop('ansible.builtin.include_tasks')
        task['ansible.builtin.debug'] = {'msg': f'DESTROY_DISPATCH {target}'}
        task.pop('vars', None)

WATCHTOWER = {'com.docker.compose.project': 'watchtower'}
cases = [
    ('empty', [], True),
    ('watchtower-only', [WATCHTOWER, WATCHTOWER], True),
    ('other-project', [WATCHTOWER, {'com.docker.compose.project': 'wordpress'}], False),
    ('unlabelled', [WATCHTOWER, {}], False),
    ('similar-project', [{'com.docker.compose.project': 'watchtower-extra'}], False),
    ('name-is-not-label', [{'name': 'watchtower'}], False),
    ('docker-failure', None, False),
]

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    docker = root / 'docker'
    docker.write_text(f'''#!{ANSIBLE.parent / 'python'}
import json, os, sys
args = sys.argv[1:]
assert args[:1] == ['ps'], args
containers = json.loads(os.environ['TEST_CONTAINERS'])
if containers is None:
    sys.exit(42)
# Every fixture represents a stopped container: omitting --all hides it.
if '--all' not in args:
    sys.exit(0)
filters = [args[i + 1] for i, value in enumerate(args) if value == '--filter']
for index, labels in enumerate(containers):
    keep = True
    for expression in filters:
        assert expression.startswith('label!='), expression
        key, value = expression[len('label!='):].split('=', 1)
        keep = keep and labels.get(key) != value
    if keep:
        print('container-' + str(index))
''')
    docker.chmod(0o755)
    for vmtype in ('lxc', 'qemu'):
        for name, containers, allowed in cases:
            play = [{
                'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                'vars': {'ansible_python_interpreter': str(ANSIBLE.parent / 'python'),
                         '_rm_destroy_guest': True, '_rm_delete_data': True,
                         'remove_kind': 'docker', 'proxmox_vmtype': vmtype,
                         'remove_guest_name': 'stack-web-test', 'instance': 'wordpress-test'},
                'environment': {'PATH': str(root) + os.pathsep + os.environ['PATH'],
                                'TEST_CONTAINERS': json.dumps(containers)},
                'tasks': tasks,
            }]
            playbook = root / 'remove.yml'
            playbook.write_text(yaml.safe_dump(play))
            result = subprocess.run(
                [str(ANSIBLE), '-i', 'localhost,', str(playbook)],
                env=os.environ | {'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'),
                                  'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1',
                                  'ANSIBLE_DISPLAY_OK_HOSTS': 'true'},
                capture_output=True, text=True, check=False,
            )
            output = result.stdout + result.stderr
            assert (result.returncode == 0) == allowed, (vmtype, name, output)
            assert ('DESTROY_DISPATCH' in output) == allowed, (vmtype, name, output)
            if allowed:
                assert f'destroy-owned-{ "lxc" if vmtype == "lxc" else "vm" }.yml' in output
            elif containers is not None:
                assert 'Docker still lists containers on it' in output, output
            print(f'ok {vmtype}: {name}: {"destroy" if allowed else "refuse"}')
