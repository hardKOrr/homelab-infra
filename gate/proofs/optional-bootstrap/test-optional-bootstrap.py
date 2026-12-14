#!/usr/bin/env python3
"""Run bootstrap imports, summaries and disabled PBS entry points with local Ansible."""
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
BOOTSTRAP = yaml.safe_load((ROOT / 'ansible/playbooks/bootstrap.yml').read_text())
SERVICES = {'monitoring': ('uptime-kuma', 'uptime_kuma'),
            'metrics': ('observability', 'prometheus_grafana'), 'backups': ('pbs', 'pbs')}


def run(plays, directory, success=True):
    path = directory / 'play.yml'
    path.write_text(yaml.safe_dump(plays))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(path)],
                            env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')},
                            capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    return result.stdout


def play(tasks):
    return dict(hosts='localhost', gather_facts=False, tasks=tasks)


with tempfile.TemporaryDirectory() as tmp:
    directory = Path(tmp)
    (directory / 'apps').mkdir()
    imports = [p for p in BOOTSTRAP if p.get('import_playbook') in
               [f'apps/{app}.yml' for app, _ in SERVICES.values()]]
    assert len(imports) == 2
    for service, (app, _) in SERVICES.items():
        if service == 'monitoring':
            continue  # Reached through provider.yml, checked below.
        (directory / f'apps/{app}.yml').write_text(yaml.safe_dump([play([
            {'ansible.builtin.set_fact': {'seen': '{{ seen + ["' + service + '"] }}'}}])]))
    for disabled in [[], *[[key] for key in SERVICES], list(SERVICES)]:
        infra = {key: {'provider': 'none'} for key in disabled}
        expected = [key for key in SERVICES if key not in disabled and key != 'monitoring']
        # Retained records are deliberately populated: skipping never clears them.
        registry = {key: {'provider': provider, 'instance': app}
                    for key, (app, provider) in SERVICES.items()}
        tasks = [{'ansible.builtin.set_fact': {
            'homelabinfra_config': {'infrastructure': infra},
            'homelabinfra_infra': registry, 'seen': []}}]
        output = run([play(tasks), *imports, play([
            {'ansible.builtin.assert': {'that': ['seen == ' + repr(expected),
                                                'homelabinfra_infra == ' + repr(registry)]}},
            {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/bootstrap/report-optional-services.yml')}
        ])], directory)
        for key, (app, _) in SERVICES.items():
            if key in disabled:
                assert f'skipped ({key}.provider: none)' in output
        assert output.count(': deployed.') == len(expected) + ('monitoring' not in disabled)
    # Explicit enabled choices preserve the same behavior as absent choices.
    run([play([{'ansible.builtin.set_fact': {
        'homelabinfra_config': {'infrastructure': {key: {'provider': provider}
            for key, (_, provider) in SERVICES.items()}}, 'seen': []}}]), *imports,
        play([{'ansible.builtin.assert': {'that': ['seen == ' + repr([k for k in SERVICES if k != 'monitoring'])]}}])], directory)
    # Monitoring goes through the generic provider step; an absent block means Uptime Kuma.
    monitoring_step = next(p for p in BOOTSTRAP if p.get('import_playbook') == 'provider.yml'
                           and p['vars']['provider_slot'] == 'monitoring')
    defaults = monitoring_step['vars']['provider_defaults']
    assert defaults == {'provider': 'uptime_kuma', 'instance': 'uptime-kuma'}
    provider_play = yaml.safe_load((ROOT / 'ansible/playbooks/provider.yml').read_text())[0]['vars']
    for block, expected_selection in [({}, defaults), ({'provider': 'none'}, {**defaults, 'provider': 'none'}),
                                      ({'instance': 'kuma-b'}, {**defaults, 'instance': 'kuma-b'})]:
        output = run([play([{'ansible.builtin.assert': {'that': ['_provider_selection == ' + repr(expected_selection)]},
                             'vars': {'provider_slot': 'monitoring', 'provider_defaults': defaults,
                                      'fake_config': {'infrastructure': {'monitoring': block} if block else {}},
                                      '_provider_selection': provider_play['_provider_selection'].replace(
                                          "hostvars['localhost'].homelabinfra_config", 'fake_config')}}])], directory)
    for key in SERVICES:
        output = run([play([{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/validate-providers.yml'),
                            'vars': {'provider_services': {key: {'provider': 'typo'}}}}])], directory, False)
        assert f'Unrecognized {key} provider. Allowed values:' in output
    # A disabled provider defeats a complete retained PBS connection without network work.
    output = run([play([
        {'ansible.builtin.set_fact': {
            'homelabinfra_config': {'infrastructure': {'backups': {'provider': 'none'}}},
            'homelabinfra_infra': {'backups': dict(host='https://pbs.invalid:8007', datastore='backup',
                api_token_id='fixture', api_token_secret='fixture')}}},
        {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/backup/resolve-pbs-target.yml')},
        {'ansible.builtin.assert': {'that': ['not k8s_pbs_available']}}
    ])], directory)
    # Guest facts can contain a partial platform config; localhost remains authoritative.
    run([play([
        {'ansible.builtin.set_fact': {'homelabinfra_config': {
            'infrastructure': {'backups': {'provider': 'none'}}}}},
        {'ansible.builtin.add_host': {'name': 'pbs-proof-guest', 'ansible_connection': 'local'}}
    ]), dict(hosts='pbs-proof-guest', gather_facts=False, vars={
        'homelabinfra_config': {'proxmox': {}},
        'homelabinfra_infra': {'backups': dict(host='https://pbs.invalid:8007', datastore='backup',
            api_token_id='fixture', api_token_secret='fixture')}
    }, tasks=[
        {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/backup/resolve-pbs-target.yml')},
        {'ansible.builtin.assert': {'that': ['not k8s_pbs_available']}}
    ])], directory)
    # Execute the actual entry-point prefix through the shared guard. Everything after
    # that guard must be unreachable, including instance validation and target mutation.
    for path, prefix in [('ansible/playbooks/maintenance/backup-app.yml', True),
                         ('ansible/tasks/recovery/restore-app-load.yml', False)]:
        data = yaml.safe_load((ROOT / path).read_text())
        tasks = data[0]['pre_tasks'] if prefix else data
        assert 'skip-disabled-backups.yml' in str(tasks[1])
        guard = tasks[1].copy()
        guard['ansible.builtin.import_tasks'] = str(ROOT / 'ansible/tasks/recovery/skip-disabled-backups.yml')
        output = run([play([
            {'ansible.builtin.set_fact': {'homelabinfra_config': {
                'infrastructure': {'backups': {'provider': 'none'}}}}},
            guard, {'ansible.builtin.fail': {'msg': 'Recovery dispatch must not execute'}}
        ])], directory)
        assert 'Application recovery skipped (backups.provider: none)' in output
print('optional bootstrap defaults, skips, retained records, rejection and disabled PBS paths passed')
