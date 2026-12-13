#!/usr/bin/env python3
"""Execute DNS migration between two fake providers, including refusal and retries."""
import os
import re
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}


def include(path, **variables):
    return {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks' / path),
            'vars': variables}


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'ansible').symlink_to(ROOT / 'ansible', target_is_directory=True)
    (work / 'config/apps').mkdir(parents=True)
    (work / 'config/infrastructure.yml').write_text('domain: example.test\n')
    for instance, method in [('tautulli', 'docker'), ('homepage', 'kubernetes'), ('wireguard', 'native')]:
        (work / f'config/apps/{instance}.yml').write_text(yaml.safe_dump({
            'hosting': {'method': method}, 'routing': {'identity': 'none'}}))
    providers = work / 'providers'
    for name in ['old', 'new']:
        folder = providers / name
        folder.mkdir(parents=True)
        (folder / 'wire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.assert': {'that': [
                f"homelabinfra_infra.dns.api_key == '{name}-fixture' or simulate_issuance | default(false)",
                "homelabinfra_infra.dns.api_secret is not defined" if name == 'new' else 'true',
            ]}},
            {'ansible.builtin.set_fact': {'records':
                "{{ records | combine({homelabinfra_infra.dns.provider: "
                "(records[homelabinfra_infra.dns.provider] + [wiring_domain]) | unique | list}) }}"}},
        ]))
        (folder / 'unwire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.set_fact': {'records':
                "{{ records | combine({homelabinfra_infra.dns.provider: "
                "records[homelabinfra_infra.dns.provider] | reject('equalto', wiring_domain) | list}) }}"}},
        ]))
        (folder / 'count.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.set_fact': {'_cw_counts':
                "{{ _cw_counts | combine({'dns': forced_count | default("
                "records[homelabinfra_infra.dns.provider] | select('equalto', wiring_domain) | list | length)}) }}"}},
        ]))
    # Simulate first-use account issuance and reject a stale credential on later consumers.
    wire_path = providers / 'new/wire.yml'
    wire_tasks = yaml.safe_load(wire_path.read_text())
    issue_tasks = [
        {'ansible.builtin.assert': {'that': [
            "issued_already is not defined or homelabinfra_infra.dns.api_key == 'issued-fixture'",
        ]}, 'when': 'simulate_issuance | default(false)'},
        {'ansible.builtin.set_fact': {
            'issued_already': True,
            'homelabinfra_infra': "{{ homelabinfra_infra | combine({'dns': {'api_key': 'issued-fixture'}}, recursive=True) }}",
        }, 'when': 'simulate_issuance | default(false)'},
    ]
    wire_path.write_text(yaml.safe_dump(issue_tasks + wire_tasks))
    count_path = providers / 'new/count.yml'
    count_path.write_text(yaml.safe_dump([
        {'ansible.builtin.assert': {'that': [
            "homelabinfra_infra.dns.api_key == 'issued-fixture'",
        ]}, 'when': 'simulate_issuance | default(false)'},
    ] + yaml.safe_load(count_path.read_text())))
    inventory = {'all': {'vars': {'homelabinfra_proxmox_inventory_complete': True},
                        'hosts': {'localhost': {'ansible_connection': 'local'}},
                        'children': {'lab_managed': {'hosts': {}}}}}
    for instance in ['tautulli', 'homepage', 'wireguard']:
        host = instance + '-host'
        inventory['all']['children']['lab_managed']['hosts'][host] = {
            'ansible_host': '192.0.2.25', 'proxmox_node': 'fixture-node',
            'proxmox_vmid': 101, 'proxmox_vmtype': 'lxc',
            'proxmox_tags_parsed': ['_+lab', '_' + instance]}
        inventory['all']['children']['lab_app_' + instance] = {'hosts': {host: {}}}
    inv = work / 'inventory.yml'
    inv.write_text(yaml.safe_dump(inventory))
    infra = {'domain': 'example.test', 'kubernetes': {'ingress_vip': '192.0.2.80'},
             'dns': {'provider': 'old', 'host': '192.0.2.1', 'api_key': 'old-fixture',
                     'api_secret': 'old-only-fixture',
                     'next': {'provider': 'new', 'host': '192.0.2.2', 'api_key': 'new-fixture'}}}
    domains = ['homepage.example.test', 'tautulli.example.test', 'wireguard.example.test']
    variables = {'slot': 'dns', 'homelabinfra_infra': infra,
                 'homelabinfra_dns_provider_dir': str(providers),
                 'caddy_rebuild_repo_root': str(work), 'homelabinfra_no_log': False,
                 'records': {'old': domains + ['unrelated.example.test'], 'new': []}}

    def run(name, tasks, extra=None, success=True):
        playbook = work / (name + '.yml')
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                           'vars': variables | (extra or {}), 'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', str(inv), str(playbook)],
                                env=ENV, text=True, capture_output=True)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout

    switch = include('providers/switch.yml')
    assertions = {'ansible.builtin.assert': {'that': [
        "records.old == ['unrelated.example.test']", "records.new | sort == " + repr(domains),
        "homelabinfra_infra.dns.provider == 'old'", "homelabinfra_infra.dns.next.provider == 'new'",
    ]}}
    output = run('full-and-repeat', [switch, assertions, switch, assertions])
    assert 'Promote dns.next to dns and remove next' in output
    print('ok full move and identical-config retry preserve unrelated records and caller config')
    run('first-use-credentials', [switch, assertions], {'simulate_issuance': True})
    print('ok newly issued next credentials reach every subsequent wire and count')
    for count in [0, 2, -1]:
        output = run('refuse-' + str(count), [
            {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
             'rescue': [{'ansible.builtin.assert': {'that': [
                 "'DNS switch refused' in ansible_failed_result.msg",
                 "'homepage=' in ansible_failed_result.msg", "'tautulli=' in ansible_failed_result.msg",
                 "records.old == " + repr(domains + ['unrelated.example.test']),
             ]}}]},
        ], {'forced_count': count})
    print('ok zero, duplicate and unreadable next counts refuse before any current removal')
    output = run('no-next', [switch], {'homelabinfra_infra': infra | {'dns': {'provider': 'old'}}}, False)
    assert 'dns.next' in output and 'Wire every next record' not in output
    print('ok absent dns.next refuses before discovery or mutation')
    for operation, expected in [('wire', 'wiring_domain in records.old and wiring_domain in records.new'),
                                ('unwire', 'wiring_domain not in records.old and wiring_domain not in records.new')]:
        run('dual-' + operation, [include('wiring/app.yml') if operation == 'wire' else
            next(task for task in yaml.safe_load((ROOT / 'ansible/tasks/removal/unwire.yml').read_text())
                 if task.get('name') == 'Unwire DNS') | {
                     'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/dns.yml')},
            {'ansible.builtin.assert': {'that': [expected]}}],
            {'wiring_domain': domains[0], 'wiring_app_name': 'homepage',
             'wiring_upstream_host': '192.0.2.25'})
    print('ok dual endpoint wiring/removal isolate credentials')

    # A managed next endpoint resolves independently through owned guest tags.
    managed_infra = infra | {'dns': infra['dns'] | {'next': {
        'provider': 'new', 'instance': 'homepage', 'api_key': 'new-fixture'}}}
    run('managed-next', [include('providers/dns.yml', dns_operation='wire'),
        {'ansible.builtin.assert': {'that': [
            "homelabinfra_infra.dns.next.host == '192.0.2.25'",
            "homelabinfra_infra.dns.host == '192.0.2.1'",
        ]}}], {'homelabinfra_infra': managed_infra, 'wiring_domain': domains[0]})
    print('ok managed next endpoint resolves its owned address independently')

    # Reverse-proxy slot: move routes between two fake proxies, then answer DNS with the next one.
    proxies = work / 'proxies'
    for name in ['old', 'new']:
        folder = proxies / name
        folder.mkdir(parents=True)
        key = "homelabinfra_infra.reverse_proxy.provider"
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'wire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.assert': {'that': [
                f"homelabinfra_infra.reverse_proxy.token == '{name}-fixture'",
                "homelabinfra_infra.reverse_proxy.next is not defined"]}},
            {'ansible.builtin.set_fact': {'routes': "{{ routes | combine({" + key + ": "
                "(routes[" + key + "] + [wiring_domain]) | unique | list}) }}"}}]))
        (folder / 'unwire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.set_fact': {'routes': "{{ routes | combine({" + key + ": "
                "routes[" + key + "] | reject('equalto', wiring_domain) | list}) }}"}}]))
        (folder / 'count.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.set_fact': {'_cw_counts': "{{ _cw_counts | combine({'route': forced_count | default("
                "routes[" + key + "] | select('equalto', wiring_domain) | list | length)}) }}"}}]))
    dns_fake = work / 'dns-fake/fake'
    dns_fake.mkdir(parents=True)
    (dns_fake / 'wire.yml').write_text(yaml.safe_dump([
        {'ansible.builtin.set_fact': {'answers': "{{ answers | combine({wiring_domain: wiring_ip}) }}"}}]))
    (dns_fake / 'unwire.yml').write_text(yaml.safe_dump([{'ansible.builtin.meta': 'noop'}]))
    proxy_infra = {'domain': 'example.test', 'kubernetes': {'ingress_vip': '192.0.2.80'},
                   'dns': {'provider': 'fake', 'host': '192.0.2.1'},
                   'reverse_proxy': {'provider': 'old', 'host': 'http://192.0.2.10', 'token': 'old-fixture',
                                     'next': {'provider': 'new', 'host': 'http://192.0.2.11', 'token': 'new-fixture'}}}
    proxy_variables = {'slot': 'reverse_proxy', 'homelabinfra_infra': proxy_infra,
                       'homelabinfra_reverse_proxy_provider_dir': str(proxies),
                       'homelabinfra_dns_provider_dir': str(work / 'dns-fake'),
                       'routes': {'old': [], 'new': []}, 'answers': {}}
    variables = variables | proxy_variables
    # Routes are the apps the fixture's defaults give an HTTP port; learn them from the first run.
    probe = run('proxy-probe', [switch, {'ansible.builtin.debug': {'var': 'routes'}}])
    routed = sorted(set(re.findall(r'- ([a-z]+\.example\.test)', probe.split('new:')[-1].split('old:')[0])))
    assert routed, probe
    variables['routes']['old'] = routed + ['unrelated.example.test']
    proxy_check = {'ansible.builtin.assert': {'that': [
        "routes.old == ['unrelated.example.test']", "routes.new | sort == " + repr(routed),
        "answers | dict2items | map(attribute='value') | unique | list == ['192.0.2.11']",
        "answers.keys() | sort | list == " + repr(routed),
        "homelabinfra_infra.reverse_proxy.provider == 'old'", "homelabinfra_infra.reverse_proxy.next.provider == 'new'"]}}
    output = run('proxy-full-and-repeat', [switch, proxy_check, switch, proxy_check])
    assert 'Promote reverse_proxy.next to reverse_proxy and remove next' in output
    print('ok reverse-proxy move wires next, answers DNS with next, withdraws current; second run is identical')
    for count in [0, 2, -1]:
        run('proxy-refuse-' + str(count), [
            {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
             'rescue': [{'ansible.builtin.assert': {'that': [
                 "'Reverse proxy switch refused' in ansible_failed_result.msg",
                 "routes.old == " + repr(routed + ['unrelated.example.test']), "answers == {}"]}}]}],
            {'forced_count': count})
    print('ok refused reverse-proxy move leaves current routes and every DNS record unchanged')
    run('proxy-dual-wire', [include('wiring/app.yml'),
        {'ansible.builtin.assert': {'that': ["wiring_domain in routes.old and wiring_domain in routes.new"]}}],
        {'wiring_domain': routed[0], 'wiring_app_name': 'x', 'wiring_upstream_host': '192.0.2.25',
         'wiring_skip_dns': True, 'wiring_skip_sso': True, 'wiring_skip_monitoring': True})
    run('proxy-dual-unwire', [
        next(task for task in yaml.safe_load((ROOT / 'ansible/tasks/removal/unwire.yml').read_text())
             if task.get('name') == 'Unwire reverse proxy') | {
                 'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/reverse_proxy.yml')},
        {'ansible.builtin.assert': {'that': ["routes.old | select('equalto', wiring_domain) | list | length == 0",
                                             "routes.new | select('equalto', wiring_domain) | list | length == 0"]}}],
        {'wiring_domain': routed[0], 'wiring_app_name': 'x',
         'routes': {'old': routed, 'new': routed}})
    print('ok Deploy wiring and Remove unwiring run both current and next proxies')
    output = run('proxy-no-next', [switch], {'homelabinfra_infra': proxy_infra | {'reverse_proxy': {'provider': 'old'}}}, False)
    assert 'reverse_proxy.next' in output and 'Wire every route' not in output
    print('ok absent reverse_proxy.next refuses before discovery or mutation')
