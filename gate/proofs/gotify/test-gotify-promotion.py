#!/usr/bin/env python3
"""A legacy Vault item must not change the slot midway through Gotify promotion."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import yaml
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    inventory = root / 'hosts'
    inventory.write_text('[deploy_gotify]\nlocalhost ansible_connection=local\n')
    tasks = yaml.safe_load((ROOT / 'ansible/roles/gotify/tasks/deploy-record.yml').read_text())
    for task in tasks[-1]['block']:
        include = task['ansible.builtin.include_tasks']
        if include.endswith('upsert-item.yml'):
            assert task['vars']['vault_item_merge'] is False, 'legacy provider topology must not survive in the credential item'
            stub = [{'ansible.builtin.set_fact': {'homelabinfra_infra': "{{ homelabinfra_infra | combine({'notifications': {'provider': 'ntfy', 'instance': 'ntfy'}}, recursive=True) }}"}}]
        elif include.endswith('write-generated-facts.yml'):
            stub = [{'ansible.builtin.set_fact': {'recorded': '{{ generated_facts_data }}', 'homelabinfra_infra': '{{ homelabinfra_infra | combine({generated_facts_service: generated_facts_data}, recursive=True) }}'}}]
        else:
            stub = []
        path = root / Path(include).name
        path.write_text(yaml.safe_dump(stub))
        task['ansible.builtin.include_tasks'] = str(path)
    for slot in ['current', 'next']:
        endpoint = {'provider': 'gotify', 'instance': 'gotify'}
        notification = endpoint if slot == 'current' else {'provider': 'ntfy', 'instance': 'ntfy', 'next': endpoint}
        checks = ['recorded.provider == "gotify"', 'homelabinfra_infra.notifications.provider == "gotify"'] if slot == 'current' else ['recorded.next.provider == "gotify"', 'homelabinfra_infra.notifications.provider == "ntfy"']
        play = root / 'play.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'instance': 'gotify', 'homelabinfra_infra': {'notifications': notification},
            'gotify_publish_host': 'http://192.0.2.2', 'gotify_publish_token': 'fixture',
            'fixture': True}, 'pre_tasks': [{'ansible.builtin.set_fact': {'gotify_publish_host': 'http://192.0.2.2', 'gotify_publish_token': 'fixture'}}], 'tasks': tasks + [{'ansible.builtin.assert': {'that': checks}}]}]))
        result = subprocess.run(['ansible-playbook', '-i', str(inventory), '-c', 'local', str(play)], capture_output=True, text=True,
            env=dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg')))
        assert result.returncode == 0, result.stdout + result.stderr
print('Gotify promotion keeps its selected slot through legacy credential publication')
