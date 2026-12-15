#!/usr/bin/env python3
"""Regression: Switch Provider locked the runner out of its Vault-mode marker.

Exercise the guest notification directory and credential tasks with a co-located
runner, keeping its state readable while the notification command stays private.
"""
import copy
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

import yaml
from repo_root import ROOT

source = yaml.safe_load((ROOT / 'ansible/tasks/bootstrap/configure-unattended-upgrades.yml').read_text())
names = ['Create homelab-infra credential directory', 'Install the guest notification command']
tasks = [copy.deepcopy(next(t for t in source if t.get('name') == name)) for name in names]
for task in tasks:
    module = task.get('ansible.builtin.file', task.get('ansible.builtin.copy'))
    assert module['owner'] == module['group'] == 'root'
    # Run without root; production ownership is checked above.
    del module['owner'], module['group']

with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    shared = root / 'homelab-infra'
    shared.mkdir(mode=0o755)
    state = shared / 'state'
    state.mkdir()
    marker = state / 'vault-mode'
    marker.write_text('ready')
    command = root / 'lab-notify'
    tasks[0]['ansible.builtin.file']['path'] = str(shared)
    tasks[1]['ansible.builtin.copy']['dest'] = str(command)
    play = root / 'play.yml'
    play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
        'vars': {'_guest_notifications_enabled': True, 'notify_guest_command': 'echo private-token'},
        'tasks': tasks}]))
    for _ in range(2):
        result = subprocess.run([shutil.which('ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)],
            capture_output=True, text=True, env=dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg')))
        assert result.returncode == 0, result.stdout + result.stderr
        assert stat.S_IMODE(shared.stat().st_mode) == 0o755, 'guest task locked runner out of shared directory'
        assert marker.read_text() == 'ready'
        assert stat.S_IMODE(command.stat().st_mode) == 0o700, 'publish credential exposed to other users'
print('guest notifications preserve runner directory access and keep the command root-only on repeat runs')
