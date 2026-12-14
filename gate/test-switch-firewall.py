#!/usr/bin/env python3
"""Run Switch Provider for the firewall slot between two fake providers.

Guards against: a refused move changing the current provider, a repeat run after a
complete move failing or duplicating rules, the old base rules or node alias being
removed, and the two endpoints sharing credentials. Needs the Ansible venv.
"""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
INSTANCES = {'tautulli': 'docker', 'homepage': 'kubernetes', 'wireguard': 'native',
             'radarr': 'native'}


def fact(**values):
    return {'ansible.builtin.set_fact': values}


def note(key):
    return fact(**{key: "{{ " + key + " | combine({homelabinfra_infra.firewall.provider: "
                  "(" + key + "[homelabinfra_infra.firewall.provider] | default([])) + [wiring_app_name | default('-')]}) }}"})


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'ansible').symlink_to(ROOT / 'ansible', target_is_directory=True)
    (work / 'config/apps').mkdir(parents=True)
    (work / 'config/infrastructure.yml').write_text('domain: example.test\n')
    for instance, method in INSTANCES.items():
        (work / f'config/apps/{instance}.yml').write_text(yaml.safe_dump({
            'hosting': {'method': method}, 'routing': {'identity': 'none'}} | ({} if instance == 'radarr' else {
            'firewall': {'methods': ['docker', 'kubernetes', 'native'],
                         'egress': [{'name': 'out', 'protocol': 'TCP', 'port': 443}]}})))
    providers = work / 'providers'
    for name in ['old', 'new']:
        folder = providers / name
        folder.mkdir(parents=True)
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'open-access.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.assert': {'that': [
                f"homelabinfra_infra.firewall.api_key == '{name}-fixture'",
                "homelabinfra_infra.firewall.next is not defined"]}},
            fact(rules="{{ rules | combine({homelabinfra_infra.firewall.provider: "
                       "(rules[homelabinfra_infra.firewall.provider] | combine({wiring_app_name: "
                       "wiring_firewall.egress | length}))}) }}")]))
        (folder / 'withdraw-access.yml').write_text(yaml.safe_dump([
            fact(rules="{{ rules | combine({homelabinfra_infra.firewall.provider: "
                       "(rules[homelabinfra_infra.firewall.provider] | dict2items "
                       "| rejectattr('key', 'equalto', wiring_app_name) | items2dict)}) }}")]))
        (folder / 'count.yml').write_text(yaml.safe_dump([
            fact(firewall_rule_count="{{ forced_counts[homelabinfra_infra.firewall.provider] | default("
                 "rules[homelabinfra_infra.firewall.provider][wiring_app_name] | default(0)) | int }}")]))
        for operation in ['account', 'cluster-alias']:
            (folder / f'{operation}.yml').write_text(yaml.safe_dump([note('ran_' + operation.replace('-', '_'))]))
        # base.yml records the base payload of the endpoint it was run for.
        (folder / 'base.yml').write_text(yaml.safe_dump([
            note('ran_base'), fact(base_used="{{ homelabinfra_infra.firewall.base }}")]))
    inventory = {'all': {'vars': {'homelabinfra_proxmox_inventory_complete': True},
                         'hosts': {'localhost': {'ansible_connection': 'local'}},
                         'children': {'lab_managed': {'hosts': {}}}}}
    for instance in INSTANCES:
        host = instance + '-host'
        inventory['all']['children']['lab_managed']['hosts'][host] = {
            'ansible_host': '192.0.2.25', 'proxmox_node': 'fixture-node',
            'proxmox_vmid': 101, 'proxmox_vmtype': 'lxc',
            'proxmox_tags_parsed': ['_+lab', '_' + instance]}
        inventory['all']['children']['lab_app_' + instance] = {'hosts': {host: {}}}
    inv = work / 'inventory.yml'
    inv.write_text(yaml.safe_dump(inventory))
    infra = {'domain': 'example.test',
             'kubernetes': {'ingress_vip': '192.0.2.80', 'instance': 'k3s', 'firewall_alias': 'k3s_nodes',
                            'nodes': [{'name': 'n1', 'ip_address': '192.0.2.31'}]},
             'firewall': {'provider': 'old', 'host': '192.0.2.1', 'api_key': 'old-fixture',
                          'base': {'enabled': False, 'rules': 'old-base'},
                          'next': {'provider': 'new', 'host': '192.0.2.2', 'api_key': 'new-fixture',
                                   'base': {'enabled': True, 'rules': 'new-base'}}}}
    # radarr declares no access: any rules it has on the old provider come from a deploy hook.
    start = {'old': {i: 1 for i in INSTANCES if i != 'radarr'} | {'unrelated': 3}, 'new': {}}
    variables = {'slot': 'firewall', 'homelabinfra_infra': infra,
                 'homelabinfra_firewall_provider_dir': str(providers),
                 'caddy_rebuild_repo_root': str(work), 'homelabinfra_no_log': False,
                 'rules': start, 'forced_counts': {},
                 'ran_account': {}, 'ran_base': {}, 'ran_cluster_alias': {}}

    def run(name, tasks, extra=None, success=True):
        playbook = work / (name + '.yml')
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                           'vars': variables | (extra or {}), 'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', str(inv), str(playbook)],
                                env=ENV, text=True, capture_output=True)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout

    switch = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/switch.yml')}
    moved = {'ansible.builtin.assert': {'that': [
        "rules.old == {'unrelated': 3}", "rules.new == {'tautulli': 1, 'homepage': 1, 'wireguard': 1}",
        "ran_account.new | unique == ['-'] and ran_base.new | unique == ['-'] and ran_cluster_alias.new | unique == ['-']",
        "base_used.rules == 'new-base'",
        "ran_base.old is not defined and ran_cluster_alias.old is not defined",
        "homelabinfra_infra.firewall.provider == 'old'", "homelabinfra_infra.firewall.next.provider == 'new'"]}}
    output = run('full-and-repeat', [switch, moved, switch, moved])
    assert "operator's to retire" in output
    print('ok full move, then a second run, keep unrelated rules and the old base and alias')

    unbased = infra | {'firewall': infra['firewall'] | {'base': {'enabled': True, 'rules': 'old-base'},
                       'next': infra['firewall']['next'] | {'base': {'enabled': False}}}}
    run('next-base-disabled', [switch, {'ansible.builtin.assert': {'that': ['ran_base.new is not defined']}}],
        {'homelabinfra_infra': unbased})
    print('ok the next endpoint own base flag and payload decide base reconciliation')

    for counts in [{'new': 0}, {'new': 2}, {'new': -1}]:
        run('refuse-' + str(counts['new']), [
            {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
             'rescue': [{'ansible.builtin.assert': {'that': [
                 "'Firewall switch refused' in ansible_failed_result.msg",
                 "'tautulli=' in ansible_failed_result.msg", "'homepage=' in ansible_failed_result.msg",
                 "rules.old == " + repr(start['old'])]}}]}], {'forced_counts': counts})
    print('ok zero, duplicate and unreadable next counts refuse before any withdrawal')

    run('refuse-hook-rules', [{'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
        'rescue': [{'ansible.builtin.assert': {'that': [
            "'radarr=2/0' in ansible_failed_result.msg", "'tautulli=' not in ansible_failed_result.msg",
            "rules.old.radarr == 2 and rules.old.tautulli == 1"]}}]}],
        {'rules': {'old': start['old'] | {'radarr': 2}, 'new': {}}})
    print('ok an instance whose only rules come from a deploy hook refuses the move')

    run('refuse-current', [{'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
        'rescue': [{'ansible.builtin.assert': {'that': [
            "'tautulli=2/1' in ansible_failed_result.msg", "'homepage=' not in ansible_failed_result.msg",
            "rules.old.tautulli == 2 and rules.old.unrelated == 3"]}}]}],
        {'rules': {'old': start['old'] | {'tautulli': 2}, 'new': {}}})
    print('ok a differing current count names only that instance')

    output = run('no-next', [switch], {'homelabinfra_infra': infra | {'firewall': {'provider': 'old'}}}, False)
    assert 'firewall.next' in output and 'Open every instance' not in output
    run('other-slot', [switch], {'slot': 'mail'}, False)
    print('ok an absent firewall.next or unsupported slot refuses before any change')

    dual = [{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/firewall.yml'),
             'vars': {'firewall_operation': 'open-access', 'wiring_app_name': 'tautulli',
                      'wiring_firewall': {'egress': [{'name': 'out'}]}}},
            {'ansible.builtin.assert': {'that': [
                "rules.old.tautulli == 1 and rules.new.tautulli == 1",
                "homelabinfra_infra.firewall.next is defined"]}},
            {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/firewall.yml'),
             'vars': {'firewall_operation': 'withdraw-access', 'wiring_app_name': 'tautulli'}},
            {'ansible.builtin.assert': {'that': [
                "'tautulli' not in rules.old and 'tautulli' not in rules.new"]}}]
    run('dual', dual)
    print('ok Deploy and Remove dispatch reach both providers with separate credentials')
