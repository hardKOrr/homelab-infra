#!/usr/bin/env python3
"""Exercise authored notifications staging/promotion through the actual config loader."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                           if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    for folder in ['ansible/vars', 'ansible/tasks', 'ansible/playbooks/maintenance', 'config/.generated']:
        (work / folder).mkdir(parents=True)
    shutil.copy(ROOT / 'ansible/vars/homelabinfra-defaults.yml', work / 'ansible/vars')
    shutil.copy(ROOT / 'ansible/tasks/load-user-vars.yml', work / 'ansible/tasks')
    (work / 'ansible/tasks/register-secret.yml').write_text('[]\n')
    current = {'provider': 'ntfy', 'instance': 'ntfy', 'host': 'http://192.0.2.1', 'topic': 'lab'}
    pending = {'provider': 'gotify', 'instance': 'gotify', 'host': 'http://192.0.2.2'}
    vault = {'notifications': {'token': 'fixture-current'},
             'notifications-next': {'token': 'fixture-next', 'provider': 'ntfy', 'instance': 'ntfy', 'host': 'http://192.0.2.99'}}
    (work / 'vault.json').write_text(json.dumps(vault))
    for name, authored, recorded, expected, next_expected in [
        ('stage', {'provider': 'ntfy', 'instance': 'ntfy',
                   'next': {'provider': 'gotify', 'instance': 'gotify'}},
         current, 'ntfy', 'gotify'),
        ('promote', {'provider': 'gotify', 'instance': 'gotify'},
         {**current, 'next': pending}, 'gotify', None),
        ('recorded-next', {'provider': 'ntfy', 'instance': 'ntfy',
                           'next': {'provider': 'gotify', 'instance': 'gotify'}},
         {**current, 'next': pending}, 'ntfy', 'gotify'),
        ('cancel', {'provider': 'ntfy', 'instance': 'ntfy'},
         {**current, 'next': pending}, 'ntfy', None),
        ('disable', {'provider': 'none'}, current, 'none', None),
    ]:
        (work / 'config/infrastructure.yml').write_text(yaml.safe_dump({'notifications': authored}))
        (work / 'config/.generated/facts.yml').write_text(yaml.safe_dump({
            'notifications': recorded, 'monitoring': {'provider': 'uptime_kuma'}}))
        checks = [f"homelabinfra_infra.notifications.provider == '{expected}'",
                  "homelabinfra_infra.notifications.token == 'fixture-current'",
                  "homelabinfra_infra.monitoring.provider == 'uptime_kuma'"]
        if next_expected:
            checks += [f"homelabinfra_infra.notifications.next.provider == '{next_expected}'",
                       "homelabinfra_infra.notifications.next.token == 'fixture-next'"]
            if name == 'recorded-next':
                checks += ["homelabinfra_infra.notifications.next.host == 'http://192.0.2.2'"]
        else:
            checks += ['homelabinfra_infra.notifications.next is not defined']
        load = {'ansible.builtin.include_tasks': str(work / 'ansible/tasks/load-user-vars.yml')}
        verify = {'ansible.builtin.assert': {'that': checks}}
        play = work / 'ansible/playbooks/maintenance/proof.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                        'tasks': [load, verify, load, verify]}]))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)],
                                env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'),
                                     'HOMELABINFRA_VAULT_FILE': str(work / 'vault.json')},
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        print(f'{name}: authored notifications and isolated credentials survive repeat load')
