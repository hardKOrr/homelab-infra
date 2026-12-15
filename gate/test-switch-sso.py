#!/usr/bin/env python3
"""Run Switch Provider for the SSO slot between two fake providers.

Guards against: a refused move changing the current provider or a route, a repeat run after
a complete move failing, forward-auth routes still enforcing through the current provider
after the move or before every count matched, an instance with identity none or no route
being wired, the two endpoints sharing a token, a count compared to the wrong expectation
for the identity mode, and Deploy or Remove reaching only one provider. Needs the Ansible venv.
"""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
ROUTING = {
    'tautulli': ('docker', {'identity': 'forward_auth'}),
    'homepage': ('kubernetes', {'identity': 'forward_auth'}),
    'radarr': ('native', {'identity': 'catalog'}),
    'plex': ('docker', {'identity': 'none'}),
    'mosquitto': ('docker', {'identity': 'forward_auth', 'proxy': 'none'}),
}


def fact(**values):
    return {'ansible.builtin.set_fact': values}


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'ansible').symlink_to(ROOT / 'ansible', target_is_directory=True)
    (work / 'config/apps').mkdir(parents=True)
    (work / 'config/infrastructure.yml').write_text('domain: example.test\n')
    for instance, (method, routing) in ROUTING.items():
        (work / f'config/apps/{instance}.yml').write_text(yaml.safe_dump(
            {'hosting': {'method': method}, 'routing': routing, 'app': {'port': 8080}}))
    sso = work / 'sso'
    for name in ['old', 'new']:
        folder = sso / name
        folder.mkdir(parents=True)
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'wire.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.assert': {'that': [
                f"homelabinfra_infra.sso.token == '{name}-fixture'", 'homelabinfra_infra.sso.next is not defined']}},
            fact(objects=f"{{{{ objects | combine({{'{name}': objects['{name}'] | combine({{wiring_app_name: wiring_identity_mode}})}}) }}}}",
                 events=f"{{{{ events + ['wire:{name}:' ~ wiring_app_name] }}}}")]))
        (folder / 'unwire.yml').write_text(yaml.safe_dump([
            fact(objects=f"{{{{ objects | combine({{'{name}': objects['{name}'] | dict2items "
                         "| rejectattr('key', 'equalto', wiring_app_name) | items2dict}) }}",
                 events=f"{{{{ events + ['unwire:{name}:' ~ wiring_app_name] }}}}",
                 sso_unwire_answered="{{ answers.get('%s', true) }}" % name)]))
        (folder / 'count.yml').write_text(yaml.safe_dump([
            fact(_cw_counts=f"{{{{ _cw_counts | combine({{"
                            f"'sso_application': forced.get('{name}', 1 if wiring_app_name in objects['{name}'] else 0),"
                            f"'sso_provider': forced_provider.get('{name}', 1 if objects['{name}'].get(wiring_app_name, '') in ['oidc', 'forward_auth'] else 0)}}) }}}}")]))
    proxy = work / 'proxy/rp'
    proxy.mkdir(parents=True)
    (proxy / 'wire.yml').write_text(yaml.safe_dump([
        fact(routes="{{ routes | combine({wiring_app_name: homelabinfra_infra.sso.provider}) }}",
             events="{{ events + ['route:' ~ wiring_app_name ~ ':' ~ homelabinfra_infra.sso.provider] }}")]))
    inventory = {'all': {'vars': {'homelabinfra_proxmox_inventory_complete': True},
                         'hosts': {'localhost': {'ansible_connection': 'local'}},
                         'children': {'lab_managed': {'hosts': {}}}}}
    for instance in ROUTING:
        host = instance + '-host'
        inventory['all']['children']['lab_managed']['hosts'][host] = {
            'ansible_host': '192.0.2.25', 'proxmox_node': 'fixture-node',
            'proxmox_vmid': 101, 'proxmox_vmtype': 'lxc',
            'proxmox_tags_parsed': ['_+lab', '_' + instance]}
        inventory['all']['children']['lab_app_' + instance] = {'hosts': {host: {}}}
    inv = work / 'inventory.yml'
    inv.write_text(yaml.safe_dump(inventory))
    infra = {'domain': 'example.test', 'kubernetes': {'ingress_vip': '192.0.2.80', 'instance': 'k3s'},
             'reverse_proxy': {'provider': 'rp', 'instance': 'caddy'},
             'sso': {'provider': 'old', 'instance': 'ak-a', 'token': 'old-fixture',
                     'next': {'provider': 'new', 'instance': 'ak-b', 'token': 'new-fixture'}}}
    wired = {'tautulli': 'forward_auth', 'homepage': 'forward_auth', 'radarr': 'catalog'}
    start = {'old': wired | {'unrelated': 'catalog'}, 'new': {}}
    variables = {'slot': 'sso', 'homelabinfra_infra': infra,
                 'homelabinfra_sso_provider_dir': str(sso), 'homelabinfra_reverse_proxy_provider_dir': str(work / 'proxy'),
                 'caddy_rebuild_repo_root': str(work), 'homelabinfra_no_log': False,
                 'objects': start, 'routes': {}, 'events': [], 'forced': {}, 'forced_provider': {}, 'answers': {}}

    def run(name, tasks, extra=None, success=True):
        playbook = work / (name + '.yml')
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                           'vars': variables | (extra or {}), 'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', str(inv), str(playbook)],
                                env=ENV, text=True, capture_output=True)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout

    def check(*conditions):
        return {'ansible.builtin.assert': {'that': list(conditions)}}

    switch = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/switch.yml')}
    moved = check(
        "objects.old == {'unrelated': 'catalog'}",
        "objects.new == {'tautulli': 'forward_auth', 'homepage': 'forward_auth', 'radarr': 'catalog'}",
        "routes == {'tautulli': 'new', 'homepage': 'new'}",
        "homelabinfra_infra.sso.provider == 'old'", "homelabinfra_infra.sso.token == 'old-fixture'",
        "homelabinfra_infra.sso.next.provider == 'new'",
        "events | select('match', 'route:') | unique | sort == ['route:homepage:new', 'route:tautulli:new']",
        "events.index('route:tautulli:new') > events.index('wire:new:radarr')",
        "events.index('route:tautulli:new') < events.index('unwire:old:tautulli')")
    output = run('full-and-repeat', [switch, moved, switch, moved])
    assert 'do not move' in output and 'Promote sso.next' in output
    print('ok full move, then a second run: next wired and counted, route enforced by next, current unwired after')

    for name, extra in {'application': {'forced': {'new': 0}}, 'duplicate': {'forced': {'new': 2}},
                        'unreadable': {'forced': {'new': -1}},
                        'provider': {'forced_provider': {'new': 0}}}.items():
        run('refuse-' + name, [
            {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
             'rescue': [check(
                 "'SSO switch refused' in ansible_failed_result.msg",
                 "'tautulli:' in ansible_failed_result.msg",
                 "'plex' not in ansible_failed_result.msg and 'mosquitto' not in ansible_failed_result.msg",
                 "objects.old == " + repr(start['old']), "routes == {}",
                 "events | select('match', 'route:|unwire:') | list == []")]}], extra)
    print('ok a wrong application or provider count refuses, naming instances, before any route or removal')

    oidc_config = work / 'config/apps/homepage.yml'
    original = oidc_config.read_text()
    oidc_config.write_text(yaml.safe_dump({'hosting': {'method': 'kubernetes'}, 'routing': {'identity': 'oidc'}, 'app': {'port': 8080}}))
    run('refuse-oidc', [
        {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
         'rescue': [check("'homepage' in ansible_failed_result.msg and 'oidc' in ansible_failed_result.msg",
                          "objects.old == " + repr(start['old']), "objects.new == {}", "routes == {}", "events == []")]}])
    oidc_config.write_text(original)
    print('ok an OIDC consumer refuses the switch before any provider or route changes')

    # An catalog instance expects a provider object; catalog expects none.
    run('catalog-provider', [
        {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
         'rescue': [check("'radarr: application=1 provider=1' in ansible_failed_result.msg",
                          "'tautulli' not in ansible_failed_result.msg")]}],
        {'forced_provider': {'new': 1}, 'objects': {'old': {'radarr': 'catalog'}, 'new': {}}})
    print('ok a provider object on a catalog instance refuses')

    run('unanswered', [
        {'block': [switch, {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
         'rescue': [check("'did not answer for' in ansible_failed_result.msg", "routes == {'tautulli': 'new', 'homepage': 'new'}")]}],
        {'answers': {'old': False}})
    print('ok a current provider that cannot answer is reported after routes moved')

    run('no-next', [switch], {'homelabinfra_infra': infra | {'sso': {'provider': 'old'}}}, False)
    run('other-slot', [switch], {'slot': 'mail'}, False)
    print('ok an absent sso.next or unsupported slot refuses before any change')

    deploy_remove = [
        {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/wiring/app.yml'),
         'vars': {'wiring_app_name': 'newapp', 'wiring_identity_mode': 'oidc', 'wiring_skip_reverse_proxy': True,
                  'wiring_skip_monitoring': True, 'wiring_skip_dns': True}},
        check("objects.old.newapp == 'oidc' and objects.new.newapp == 'oidc'",
              "homelabinfra_infra.sso.next is defined", "homelabinfra_infra.sso.token == 'old-fixture'"),
        {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/sso.yml'),
         'vars': {'sso_operation': 'unwire', 'wiring_app_name': 'newapp'}},
        check("'newapp' not in objects.old and 'newapp' not in objects.new"),
        {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/sso.yml'),
         'vars': {'sso_operation': 'unwire', 'wiring_app_name': 'newapp'}},
    ]
    run('dual', deploy_remove + [check('sso_unwire_answered')])
    run('dual-unanswered', deploy_remove + [check('not sso_unwire_answered')], {'answers': {'new': False}})
    print('ok Deploy and Remove dispatch reach both providers with separate tokens')

    route = [{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/reverse_proxy.yml'),
              'vars': {'reverse_proxy_operation': 'wire', 'wiring_app_name': 'tautulli'}},
             check("routes == {'tautulli': 'old'}")]
    run('route', route)
    print('ok while sso.next is set a forward-auth route enforces through the current provider')
