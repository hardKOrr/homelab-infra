#!/usr/bin/env python3
"""Regression: first live Nextcloud Deploy stopped on an absent background-job setting.

Accept occ's empty rc=1 for that lookup, while preserving actual command failures.
"""
import os
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
init_plugin_loader()


def load(name):
    return yaml.safe_load((ROOT / 'ansible/roles/nextcloud/tasks' / name).read_text())


def render(value, context):
    return Templar(loader=DataLoader(), variables=context).template(value)


background = next(t for t in load('main.yml') if t.get('register') == '_nextcloud_background')
for rc, stdout, stderr, failed in [(0, 'cron', '', False), (1, '', '', False),
                                  (1, '', 'database error', True), (2, '', '', True)]:
    assert bool(render('{{ ' + background['failed_when'] + ' }}', {
        '_nextcloud_background': {'rc': rc, 'stdout': stdout, 'stderr': stderr}})) == failed
print('Nextcloud absent background mode and command failure proof passed')
