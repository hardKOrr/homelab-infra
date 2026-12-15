#!/usr/bin/env python3
"""Exercise the shared sequence and provider rejection with local Ansible tasks."""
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


def run(tasks, directory, success=True):
    play = directory / 'play.yml'
    play.write_text(yaml.safe_dump([dict(hosts='localhost', gather_facts=False, tasks=tasks)]))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                            env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')},
                            capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    return result.stdout


with tempfile.TemporaryDirectory() as tmp:
    directory = Path(tmp)
    (directory / 'tasks').mkdir()
    (directory / 'vars').mkdir()
    for file in ('app.yml',):
        shutil.copy(ROOT / 'ansible/tasks/wiring' / file, directory / 'tasks' / file)
    for provider, service in [('caddy', 'reverse_proxy'), ('authentik', 'sso'),
                              ('uptime-kuma', 'monitoring'), ('pihole', 'dns')]:
        target = directory / ('providers/dns/pihole/wire.yml' if service == 'dns'
                              else 'providers/reverse_proxy/caddy/wire.yml' if service == 'reverse_proxy'
                              else 'providers/monitoring/uptime_kuma/wire.yml' if service == 'monitoring'
                              else 'providers/sso/authentik/wire.yml')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump([
            {'ansible.builtin.set_fact': {'seen': '{{ seen + ["' + service + '"] }}'}}]))
    for file in ('dns.yml', 'dns-target.yml', 'reverse_proxy.yml', 'reverse_proxy-target.yml',
                 'monitoring.yml', 'monitoring-target.yml', 'sso.yml', 'sso-target.yml'):
        shutil.copy(ROOT / 'ansible/tasks/providers' / file, directory / 'providers' / file)
    services = dict(reverse_proxy=dict(provider='caddy'), sso=dict(provider='authentik'),
                    monitoring=dict(provider='uptime_kuma'), dns=dict(provider='pihole'))
    order = list(services)
    cases = [({}, order), ({'homelabinfra_infra': {}}, []),
             ({'homelabinfra_infra': {k: {'provider': 'none'} for k in order}}, []),
             ({'wiring_identity_mode': 'none'}, ['reverse_proxy', 'monitoring', 'dns'])]
    for service in order:
        cases.append(({f'wiring_skip_{service}': True}, [s for s in order if s != service]))
        cases.append(({'homelabinfra_infra': {**services, service: {}}},
                      [s for s in order if s != service]))
        cases.append(({'homelabinfra_infra': {**services, service: {'provider': 'none'}}},
                      [s for s in order if s != service]))
    tasks = []
    for overrides, expected in cases:
        tasks += [{'ansible.builtin.set_fact': {'seen': []}},
                  {'ansible.builtin.include_tasks': str(directory / 'tasks/app.yml'),
                   'vars': {'homelabinfra_infra': services, **overrides}},
                  {'ansible.builtin.assert': {'that': ['seen == ' + repr(expected)]}}]
    run(tasks, directory)
    # A separate play has no dispatcher facts from the earlier cases.
    tasks = [{'ansible.builtin.set_fact': {'seen': []}},
              {'ansible.builtin.include_tasks': str(directory / 'tasks/app.yml')},
              {'ansible.builtin.assert': {'that': ['seen == []']}}]
    run(tasks, directory)
    shutil.copy(ROOT / 'ansible/tasks/validate-providers.yml', directory / 'tasks')
    shutil.copy(ROOT / 'ansible/vars/providers.yml', directory / 'vars')
    def validate(values, success=True):
        return run([{'ansible.builtin.include_tasks': str(directory / 'tasks/validate-providers.yml'),
                     'vars': {'provider_services': values}}], directory, success)
    slots = ('dns', 'firewall', 'monitoring', 'notifications', 'reverse_proxy', 'sso')
    for slot in slots:
        shutil.copytree(ROOT / f'ansible/tasks/providers/{slot}',
                        directory / f'tasks/providers/{slot}')
    validate({})
    choices = yaml.safe_load((directory / 'vars/providers.yml').read_text())['homelabinfra_provider_choices']
    for slot in slots:
        assert slot not in choices
        choices[slot] = ['none'] + sorted(
            p.name for p in (ROOT / f'ansible/tasks/providers/{slot}').iterdir() if p.is_dir())
    assert choices['notifications'] == ['none', 'ntfy']
    assert choices['reverse_proxy'] == ['none', 'caddy', 'nginx']
    assert choices['sso'] == ['none', 'authentik']
    bootstrap = (ROOT / 'rundeck/bootstrap-rundeck.sh').read_text()
    assert 'Notifications ($(notifications_provider_choices))' in bootstrap
    assert 'DNS provider ($(dns_provider_choices))' in bootstrap
    assert 'AdGuard' not in bootstrap and 'adguard)' not in bootstrap
    for service, values in choices.items():
        assert 'none' in values
        for value in values:
            validate({service: {'provider': value}})
    for service in choices:
        validate({service: {'provider': 'unknown'}}, False)
    for path in ('ansible/playbooks/bootstrap.yml', 'ansible/tasks/decommission/unwire.yml'):
        assert 'tasks/validate-providers.yml' in (ROOT / path).read_text() or '../validate-providers.yml' in (ROOT / path).read_text()
    validate({'reverse_proxy': {'provider': 'nginx'}})
    for service, value in [('dns', 'unknown'),
                           ('notifications', 'gotify'), ('notifications', 'discord'),
                           ('monitoring', 'unknown')]:
        output = validate({service: {'provider': value}}, False)
        assert f'Unrecognized {service} provider. Allowed values:' in output
    for caller in ('deploy', 'caddy', 'pbs', 'proxmox-datacenter-manager'):
        text = (ROOT / f'ansible/playbooks/apps/{caller}.yml').read_text()
        assert 'tasks/wiring/app.yml' in text
        # Deploy separately monitors unrouted services that have no web wiring.
        if caller != 'deploy':
            assert 'providers/monitoring/' not in text
    assert 'tasks/wiring/app.yml' in (ROOT / 'ansible/roles/wireguard/tasks/deploy-wire.yml').read_text()
print('shared wiring order, skip matrix and provider validation passed')
