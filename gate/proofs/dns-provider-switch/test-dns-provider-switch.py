#!/usr/bin/env python3
"""Prove pending endpoint validation and the Switch Provider operator entry point."""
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

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    config = work / 'config'
    shutil.copytree(ROOT / 'gate/fixtures/config-loading/valid', config)
    source = yaml.safe_load((config / 'infrastructure.yml').read_text())
    cases = [
        ({'provider': 'pihole', 'host': '192.0.2.53'}, True),
        ({'provider': 'pihole', 'instance': 'pihole-next'}, True),
        ({'provider': 'opnsense', 'host': '192.0.2.53'}, True),
        ({'provider': 'opnsense', 'host': source['dns']['host']}, False),
        ({'provider': 'pihole'}, False),
        ({'provider': 'missing-folder', 'host': '192.0.2.53'}, False),
        ('malformed', False),
    ]
    for pending, accepted in cases:
        infra = source | {'dns': source['dns'] | {'next': pending}}
        (config / 'infrastructure.yml').write_text(yaml.safe_dump(infra))
        result = subprocess.run(['bash', str(ROOT / 'ansible/scripts/config-doctor.sh'), str(config)],
                                capture_output=True, text=True, env=ENV)
        assert (result.returncode == 0) == accepted, result.stdout + result.stderr
        if not accepted:
            assert 'dns.next' in result.stdout, result.stdout
        play = work / 'validate.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
            'vars': {'provider_services': infra}, 'tasks': [
                {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/validate-providers.yml')}]}]))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                                capture_output=True, text=True, env=ENV)
        assert (result.returncode == 0) == accepted, result.stdout + result.stderr
    # reverse_proxy.next: an unknown provider is reported without a traceback; `app: none`
    # providers (nginx) need only a host, app-backed ones (caddy) need an instance.
    base = {'provider': 'caddy', 'instance': 'caddy'}
    for pending, accepted in [({'provider': 'nginx', 'host': 'http://192.0.2.60'}, True),
                              ({'provider': 'caddy', 'host': 'http://192.0.2.60'}, False),
                              ({'provider': 'typo', 'host': 'http://192.0.2.60'}, False)]:
        infra = source | {'reverse_proxy': base | {'next': pending}}
        (config / 'infrastructure.yml').write_text(yaml.safe_dump(infra))
        result = subprocess.run(['bash', str(ROOT / 'ansible/scripts/config-doctor.sh'), str(config)],
                                capture_output=True, text=True, env=ENV)
        assert 'Traceback' not in result.stdout + result.stderr, result.stdout + result.stderr
        assert ('reverse_proxy.next' not in result.stdout) == accepted, result.stdout + result.stderr
    # An instance is the stable identity even if its cached host changed.
    source['dns'] = {'provider': 'pihole', 'instance': 'pihole', 'host': '192.0.2.53',
                     'next': {'provider': 'pihole', 'instance': 'pihole', 'host': '192.0.2.54'}}
    (config / 'infrastructure.yml').write_text(yaml.safe_dump(source))
    result = subprocess.run(['bash', str(ROOT / 'ansible/scripts/config-doctor.sh'), str(config)],
                            capture_output=True, text=True, env=ENV)
    assert result.returncode != 0 and 'same provider and instance or host as dns' in result.stdout
print('ok Config Doctor and Ansible validate independent, distinct DNS endpoints')
job = yaml.safe_load((ROOT / 'rundeck/jobs/switch-provider.yaml').read_text())[0]
assert job['name'] == 'Switch Provider' and job['multipleExecutions'] is False
assert job['options'][0]['values'] == ['dns', 'reverse_proxy', 'firewall', 'notifications', 'monitoring', 'sso', 'mail']
assert 'playbooks/maintenance/switch-provider.yml --option slot' in job['sequence']['commands'][0]['script']
print('ok Switch Provider job offers DNS and invokes the shared playbook')
