#!/usr/bin/env python3
"""PBS's guest plays delegate provisioning while retaining their method selection."""
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / 'repo_root.py').is_file())))
from repo_root import ROOT  # noqa: E402

path = ROOT / 'ansible/playbooks/apps/pbs.yml'
plays = yaml.safe_load(path.read_text())
assert len(path.read_text().splitlines()) <= 400
for index, method in enumerate(('native', 'docker')):
    tasks = plays[index]['tasks']
    assert len(tasks) == 1
    target = tasks[0]['ansible.builtin.include_tasks']
    assert target == f'../../roles/pbs/tasks/provision-{method}.yml'
    provision = yaml.safe_load((path.parent / target).read_text())
    assert provision
    assert any(t.get('ansible.builtin.meta') == 'end_play' for t in plays[index]['pre_tasks'])
print('PBS provisioning plays only orchestrate; role task files are reachable.')
