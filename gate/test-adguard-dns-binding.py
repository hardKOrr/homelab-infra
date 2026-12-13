#!/usr/bin/env python3
"""Regression: AdGuard's wildcard DNS publish collided with systemd-resolved (#1234)."""
import sys
from pathlib import Path
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT

config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/adguard-home.yml').read_text())['adguard_home_defaults']
for address in ('192.0.2.53', '198.51.100.53'):
    context = dict(app_config=config, instance='fixture', ansible_managed='fixture', ansible_host=address)
    template = (ROOT / 'ansible/roles/adguard-home/templates/docker-compose.yml.j2').read_text()
    compose = yaml.safe_load(Templar(loader=DataLoader(), variables=context).template(template))
    ports = compose['services']['adguard-home']['ports']
    assert ports == ['3000:3000', f'{address}:53:53/tcp', f'{address}:53:53/udp']
print('AdGuard DNS publishes on the guest address, preserving loopback port 53: PASS')
