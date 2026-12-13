#!/usr/bin/env python3
"""Regression: Nextcloud's external config survived Remove, breaking the fresh install.

Exercise shared mount deletion in scratch directories; substitute only mount discovery
and privilege switching. Wrong mounts and unsafe paths must leave every byte intact.
"""
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import yaml
from repo_root import ROOT

source = yaml.safe_load((ROOT / 'ansible/tasks/removal/clear-mount.yml').read_text())
with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    mount = work / 'mount'
    mount.mkdir()
    sibling = work / 'sibling'
    sibling.write_text('keep')
    for case in ['wrong-mount', 'root', 'success', 'repeat']:
        if case != 'repeat':
            (mount / 'config.php').write_text('installation identity')
        tasks = copy.deepcopy(source)
        discovery = next(t for t in tasks if t.get('register') == '_remove_mount_mountpoint')
        discovery['ansible.builtin.command']['argv'] = ['printf', '%s', str(mount) if case != 'wrong-mount' else str(sibling)]
        for task in tasks:
            argv = task.get('ansible.builtin.command', {}).get('argv', [])
            if argv and argv[0] == 'setpriv':
                task['ansible.builtin.command']['argv'] = argv[6:]
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'remove_mounts': [{'path': str(mount)}],
            'remove_mount_path': '/' if case == 'root' else str(mount),
            'remove_mount_uid': 33, 'remove_mount_gid': 33}, 'tasks': tasks}]
        path = work / 'play.yml'
        path.write_text(yaml.safe_dump(play))
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'))
        result = subprocess.run([str(Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'),
                                 '-i', 'localhost,', '-c', 'local', str(path)],
                                env=env, capture_output=True, text=True)
        if case in ['wrong-mount', 'root']:
            assert result.returncode != 0
            assert (mount / 'config.php').read_text() == 'installation identity'
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert mount.is_dir() and list(mount.iterdir()) == []
        assert sibling.read_text() == 'keep'
print('Nextcloud removal: wrong mount/root refused; dedicated contents cleared; repeat safe')
