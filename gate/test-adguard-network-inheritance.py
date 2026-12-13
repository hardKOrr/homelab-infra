#!/usr/bin/env python3
"""Regression: AdGuard lab Deploy required firewall interfaces for dormant networks (#1234)."""
from pathlib import Path
import os
import sys
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
tasks = yaml.safe_load((ROOT / 'ansible/roles/adguard-home/tasks/deploy-prepare.yml').read_text())
resolve = next(t['ansible.builtin.set_fact']['_adguard_networks'] for t in tasks
               if '_adguard_networks' in t.get('ansible.builtin.set_fact', {}))
variables = {'homelabinfra_config': {'networks': {
    'default': {'gateway': '192.0.2.1', 'cidr': '192.0.2.0/24'},
    'estate': {'ip_offset': 132},
    'nodes': {'gateway': '198.51.100.1', 'cidr': '198.51.100.0/24'}}}}
variables['app_config'] = {'app': {'port': 3000, 'dns_networks': []}}
resolved = Templar(loader=DataLoader(), variables=variables).template(resolve)
assert resolved['estate']['gateway'] == '192.0.2.1'
assert resolved['estate']['cidr'] == '192.0.2.0/24'
assert resolved['nodes']['gateway'] == '198.51.100.1'
variables.update(_adguard_networks=resolved, app_config={'app': {'port': 3000}})
rules = Templar(loader=DataLoader(), variables=variables).template(
    tasks[-1]['ansible.builtin.set_fact']['firewall_extra_egress'])
assert len(rules) == 6
assert {r['interface_host'] for r in rules} == {'192.0.2.1', '198.51.100.1'}
assert all(r['to_guest'] and r['port'] == '53' and r['sequence_before_base'] for r in rules)
variables['app_config']['app']['dns_networks'] = ['estate', 'nodes']
selected = Templar(loader=DataLoader(), variables=variables).template(resolve)
assert set(selected) == {'estate', 'nodes'}
assert selected['estate']['gateway'] == '192.0.2.1'
variables['_adguard_networks'] = selected
rules = Templar(loader=DataLoader(), variables=variables).template(
    tasks[-1]['ansible.builtin.set_fact']['firewall_extra_egress'])
assert len(rules) == 4
assert {r['protocol'] for r in rules} == {'TCP', 'UDP'}
assert all('default' not in r['name'] for r in rules)
print('AdGuard Home network inheritance: passed')
