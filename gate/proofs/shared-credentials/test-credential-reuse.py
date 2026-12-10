#!/usr/bin/env python3
"""Render shared credential generation and hosting-specific contracts for #1185."""

import os
import sys
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
init_plugin_loader()


def tasks(role, file='credentials.yml'):
    return yaml.safe_load((ROOT / 'ansible/roles' / role / 'tasks' / file).read_text())


def render(value, variables):
    return Templar(loader=DataLoader(), variables=variables).template(value)


for role, file in [('odoo', 'prepare.yml'), ('plane', 'credentials.yml'),
                   ('n8n', 'credentials.yml'), ('open-webui', 'credentials.yml'),
                   ('mautic', 'credentials.yml'), ('searxng', 'secrets.yml')]:
    step = tasks(role, file)
    generate = next(t['ansible.builtin.set_fact'] for t in step
                    if any("lookup(" in str(v) for v in t.get('ansible.builtin.set_fact', {}).values()))
    stored = {key: 'stored-' + key for key in (
        'admin_password', 'secret_key', 'live_server_secret_key', 'rabbitmq_password',
        'object_storage_access_key', 'object_storage_secret_key', 'encryption_key', 'redis_password')}
    context = {'instance': 'fixture', 'homelabinfra_vault': {'apps': {'fixture': stored}},
               'open_webui_litellm_instance': 'fixture', 'app_config': {'app': stored}}
    first = render(generate, context)
    second = render(generate, context)
    assert first == second, role
    assert all(value in stored.values() for key, value in first.items()
               if key != '_open_webui_litellm_api_key'), (role, first)
    mask = next(t for t in step if t.get('ansible.builtin.include_tasks', '').endswith('register-secret.yml'))
    masked = render(mask['vars']['register_secret_values'], {**context, **first})
    assert masked, role
    assert any(t.get('ansible.builtin.include_tasks', '').endswith('bitwarden/upsert-item.yml')
               for t in step), role

# The Kubernetes contract must render without any guest media-path fact.
store = tasks('immich')[-1]['vars']
for method in ('docker', 'native', 'kubernetes'):
    context = {'app_config': {'hosting': {'method': method}},
               '_immich_backend_fields': {'database_password': 'fixture-password'}}
    if method != 'kubernetes':
        context['_immich_media_path'] = '/srv/media'
    fields = render(store['vault_item_fields'], context)
    assert fields['database_password'] == 'fixture-password'
    assert ('media_path' in fields) == (method != 'kubernetes')

# Reject unsupported mail before the shared step can write credentials.
k8s = tasks('mautic', 'kubernetes.yml')
include = next(i for i, t in enumerate(k8s) if t.get('ansible.builtin.include_tasks') == 'credentials.yml')
assert any(t.get('ansible.builtin.assert', {}).get('that') == "wiring_mail.encryption != 'starttls'"
           for t in k8s[:include])
assert k8s[include]['vars']['mautic_credentials_mail_resolved'] is True
print('shared credential reuse, masking, Immich contracts and Mautic mail ordering: PASS')

# Direct Kubernetes entry prepares Odoo; dispatch from main skips the second include.
odoo_main = tasks('odoo', 'main.yml')
odoo_k8s = tasks('odoo', 'kubernetes.yml')
assert odoo_main[0]['ansible.builtin.include_tasks'] == 'prepare.yml'
assert 'when' not in odoo_main[0]
dispatch = next(t for t in odoo_main if t.get('ansible.builtin.include_tasks') == 'kubernetes.yml')
prepare = next(t for t in odoo_k8s if t.get('ansible.builtin.include_tasks') == 'prepare.yml')
assert render('{{ ' + prepare['when'] + ' }}', {}) is True
assert render('{{ ' + prepare['when'] + ' }}', dispatch['vars']) is False
