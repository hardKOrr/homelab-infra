#!/usr/bin/env python3
"""Regression: Loki lab Deploy rejected networks inheriting their gateway (#1237)."""
from pathlib import Path
import os
import sys
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
tasks = yaml.safe_load((ROOT / 'ansible/roles/loki/tasks/deploy-prepare.yml').read_text())
resolve = next(t['ansible.builtin.set_fact']['_loki_networks'] for t in tasks
               if '_loki_networks' in t.get('ansible.builtin.set_fact', {}))
variables = {'homelabinfra_config': {'networks': {
    'default': {'gateway': '192.0.2.1', 'cidr': '192.0.2.0/24'},
    'estate': {'ip_offset': 132},
    'nodes': {'gateway': '198.51.100.1', 'cidr': '198.51.100.0/24'}}}}
variables['app_config'] = {'app': {'port': 3100, 'push_networks': []}}
resolved = Templar(loader=DataLoader(), variables=variables).template(resolve)
assert resolved['estate']['gateway'] == '192.0.2.1'
assert resolved['estate']['cidr'] == '192.0.2.0/24'
assert resolved['nodes']['gateway'] == '198.51.100.1'
variables.update(_loki_networks=resolved, app_config={'app': {'port': 3100}})
rules = Templar(loader=DataLoader(), variables=variables).template(
    tasks[-1]['ansible.builtin.set_fact']['firewall_extra_egress'])
assert len(rules) == 3
assert {r['interface_host'] for r in rules} == {'192.0.2.1', '198.51.100.1'}
assert all(r['to_guest'] and r['port'] == '3100' and r['sequence_before_base'] for r in rules)
variables['app_config']['app']['push_networks'] = ['estate', 'nodes']
selected = Templar(loader=DataLoader(), variables=variables).template(resolve)
assert set(selected) == {'estate', 'nodes'}
assert selected['estate']['gateway'] == '192.0.2.1'
print('Loki network inheritance: passed')
