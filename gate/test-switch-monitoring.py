#!/usr/bin/env python3
"""Run Switch Provider for the monitoring slot between two fake providers.

Guards against: a refused move changing the current provider, a repeat run after a
complete move failing or duplicating monitors, the two endpoints sharing credentials, an
unrouted instance being wired, and Deploy or Remove reaching only one provider.
Needs the Ansible venv.
"""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
INSTANCES = {'tautulli': 'docker', 'homepage': 'kubernetes', 'radarr': 'native',
             'loki': 'docker', 'mosquitto': 'docker'}
PROVIDER = 'homelabinfra_infra.monitoring.provider'


def fact(**values):
    return {'ansible.builtin.set_fact': values}


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'ansible').symlink_to(ROOT / 'ansible', target_is_directory=True)
    (work / 'config/apps').mkdir(parents=True)
    (work / 'config/infrastructure.yml').write_text('domain: example.test\n')
    for instance, method in INSTANCES.items():
        # radarr has no route, so it creates no monitor on the next provider.
        (work / f'config/apps/{instance}.yml').write_text(yaml.safe_dump(
            {'hosting': {'method': method}, 'routing': {'identity': 'none'}}
            | ({'routing': {'identity': 'none', 'proxy': 'none'}} if instance == 'radarr' else {})
            # unrouted services Deploy monitors directly, over HTTP and over TCP
            | ({'routing': {'identity': 'none', 'proxy': 'none', 'monitor_type': 'http', 'monitor_path': '/ready'},
                'app': {'port': 3100}} if instance == 'loki' else {})
            | ({'routing': {'identity': 'none', 'proxy': 'none', 'monitor_type': 'port'},
                'app': {'port': 1883}} if instance == 'mosquitto' else {})))
    providers = work / 'providers'
    for name in ['old', 'new']:
        folder = providers / name
        folder.mkdir(parents=True)
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'wire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.assert': {'that': [
                f"homelabinfra_infra.monitoring.admin_password == '{name}-fixture'",
                "homelabinfra_infra.monitoring.next is not defined"]}},
            fact(monitors=f"{{{{ monitors | combine({{'{name}': monitors['{name}'] | combine("
                          "{wiring_app_name: [wiring_monitor_url, wiring_monitor_type | default('http'), wiring_monitor_port | default('')]})}) }}")]))
        (folder / 'unwire.yml').write_text(yaml.safe_dump([
            fact(monitors=f"{{{{ monitors | combine({{'{name}': monitors['{name}'] | dict2items "
                          "| rejectattr('key', 'equalto', wiring_app_name) | items2dict}) }}")]))
        (folder / 'count.yml').write_text(yaml.safe_dump([
            fact(_cw_counts=f"{{{{ _cw_counts | combine({{'monitor': forced_counts['{name}'] | default("
                            f"1 if wiring_app_name in monitors['{name}'] else 0)}}) }}}}")]))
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
             'kubernetes': {'ingress_vip': '192.0.2.80', 'instance': 'k3s'},
             'monitoring': {'provider': 'old', 'instance': 'kuma-a', 'admin_password': 'old-fixture',
                            'next': {'provider': 'new', 'instance': 'kuma-b', 'admin_password': 'new-fixture'}}}
    start = {'old': {i: ['https://x/', 'http', ''] for i in INSTANCES} | {'unrelated': ['https://u/', 'http', '']}, 'new': {}}
    variables = {'slot': 'monitoring', 'homelabinfra_infra': infra,
                 'homelabinfra_monitoring_provider_dir': str(providers),
                 'caddy_rebuild_repo_root': str(work), 'homelabinfra_no_log': False,
                 'monitors': start, 'forced_counts': {}}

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
        "monitors.old == {'unrelated': ['https://u/', 'http', '']}",
        "monitors.new == {'tautulli': ['https://tautulli.example.test/', 'http', ''], 'homepage': ['https://homepage.example.test/', 'http', ''], 'loki': ['http://192.0.2.25:3100/ready', 'http', '3100'], 'mosquitto': ['192.0.2.25', 'port', '1883']}",
        "homelabinfra_infra.monitoring.provider == 'old'", "homelabinfra_infra.monitoring.next.provider == 'new'",
        "homelabinfra_infra.monitoring.admin_password == 'old-fixture'"]}}
    output = run('full-and-repeat', [switch, moved, switch, moved])
    assert 'Promote monitoring.next' in output
    print('ok full move, then a second run, keep unrelated monitors and wire only routed instances')

    for counts in [{'new': 0}, {'new': 2}, {'new': -1}]:
        run('refuse-' + str(counts['new']), [
            {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
             'rescue': [{'ansible.builtin.assert': {'that': [
                 "'Monitoring switch refused' in ansible_failed_result.msg",
                 "'tautulli=' in ansible_failed_result.msg", "'homepage=' in ansible_failed_result.msg",
                 "'radarr=' not in ansible_failed_result.msg", "'loki=' in ansible_failed_result.msg",
                 "'mosquitto=' in ansible_failed_result.msg",
                 "monitors.old == " + repr(start['old'])]}}]}], {'forced_counts': counts})
    print('ok zero, duplicate and unreadable next counts refuse before any removal')

    output = run('no-next', [switch], {'homelabinfra_infra': infra | {'monitoring': {'provider': 'old'}}}, False)
    assert 'monitoring.next' in output and 'Wire every monitor' not in output
    run('other-slot', [switch], {'slot': 'mail'}, False)
    print('ok an absent monitoring.next or unsupported slot refuses before any change')

    dual = [{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/monitoring.yml'),
             'vars': {'monitoring_operation': 'wire', 'wiring_app_name': 'tautulli',
                      'wiring_monitor_url': 'https://t/'}},
            {'ansible.builtin.assert': {'that': [
                "monitors.old.tautulli[0] == 'https://t/' and monitors.new.tautulli[0] == 'https://t/'",
                "homelabinfra_infra.monitoring.next is defined"]}},
            {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/monitoring.yml'),
             'vars': {'monitoring_operation': 'unwire', 'wiring_app_name': 'tautulli'}},
            {'ansible.builtin.assert': {'that': [
                "'tautulli' not in monitors.old and 'tautulli' not in monitors.new"]}}]
    run('dual', dual)
    print('ok Deploy and Remove dispatch reach both providers with separate credentials')
