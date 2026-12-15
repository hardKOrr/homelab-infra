#!/usr/bin/env python3
"""The drill-owner step dispatches on the app's estate SSO provider, not the global one.

Guards against: drill_action=owner aborting when global SSO is none but the app's estate
has its own provider. Needs the Ansible venv.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
canary = yaml.safe_load((ROOT / 'ansible/playbooks/maintenance/drill-canary.yml').read_text())
block = next(t for t in canary[0]['tasks'] if t.get('when') == "drill_action == 'owner'")

with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    shutil.copytree(ROOT / 'ansible', work / 'ansible', symlinks=True)
    fake = work / 'ansible/tasks/providers/sso/fakesso'
    fake.mkdir()
    (fake / 'provider.yml').write_text('app: none\n')
    (fake / 'drill-owner.yml').write_text(yaml.safe_dump([
        {'ansible.builtin.copy': {'dest': str(work / 'owner.txt'),
                                  'content': '{{ homelabinfra_infra.sso.provider }}'}}]))
    (work / 'config').mkdir()
    (work / 'config/infrastructure.yml').write_text(yaml.safe_dump({
        'domain': 'example.test',
        'domains': {'main': {'default': True, 'domain': 'example.test'},
                    'alpha': {'domain': 'alpha.example.test'}}}))
    playbook = work / 'ansible/playbooks/maintenance/owner.yml'
    playbook.write_text(yaml.safe_dump([{
        'hosts': 'localhost', 'gather_facts': False,
        'vars': {'drill_action': 'owner'}, 'tasks': [
            {'ansible.builtin.set_fact': {
                'app_config': {'routing': {'estate': 'alpha'}},
                'homelabinfra_infra': {'domain': 'example.test', 'sso': {'provider': 'none'},
                                       'estates': {'alpha': {'sso': {'provider': 'fakesso'}}}}}},
            block]}]))
    result = subprocess.run(
        [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)], cwd=work,
        env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'), 'ANSIBLE_NOCOLOR': '1'},
        capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1500:]
    assert (work / 'owner.txt').read_text() == 'fakesso'
print('drill-owner-estate: the estate SSO provider runs the drill owner')
