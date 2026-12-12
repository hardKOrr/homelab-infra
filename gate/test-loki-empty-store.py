#!/usr/bin/env python3
"""Regression: Loki 3.6.3 omits data for a fresh store's labels (#1237)."""
from pathlib import Path
import sys
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT

guards = yaml.safe_load((ROOT / 'ansible/roles/loki/tasks/verify.yml').read_text())[-1][
    'ansible.builtin.assert']['that']
for data, expected in [(None, True), ([], True), (['service_name'], True),
                       ('frontend', False), ({'bad': 'response'}, False), (3, False)]:
    templar = Templar(loader=DataLoader(), variables={'_loki_labels': {'json': {
        'status': 'success', 'data': data}}})
    assert all(templar.template('{{ ' + g + ' }}') for g in guards) == expected
templar = Templar(loader=DataLoader(), variables={'_loki_labels': {'json': {'status': 'success'}}})
assert all(templar.template('{{ ' + g + ' }}') for g in guards)
print('Loki fresh labels response: passed')
