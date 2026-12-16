#!/usr/bin/env python3
"""Run Switch Provider for the notifications slot between two fake providers.

Guards against: a refused move changing a consumer the current provider relies on, a
second run duplicating or losing settings, the next provider's publish deciding whether a
notification counts as delivered, and the registry being edited. Also guards the live
failure where the guest play connected as the runner's own user, every guest was
unreachable, and the finish play still removed the current provider: guests are reached
as ansible.ssh_user, an unreachable guest is skipped and named, and a guest that did not
move stops the finish. Needs the Ansible venv.
"""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
SWITCH = str(ROOT / 'ansible/tasks/providers/switch.yml')
NOTIFY = str(ROOT / 'ansible/tasks/notify.yml')


def fact(**values):
    return {'ansible.builtin.set_fact': values}


def provider():
    return "homelabinfra_infra.notifications.provider"


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    providers = work / 'providers'
    for name in ['old', 'new']:
        folder = providers / name
        folder.mkdir(parents=True)
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'publish.yml').write_text(yaml.safe_dump([
            fact(published="{{ published + [" + provider() + " ~ ':' ~ notify_title] }}",
                 notify_attempted=True,
                 notify_delivered="{{ delivery[" + provider() + "] }}",
                 notify_detail="{{ 200 if delivery[" + provider() + "] else 503 }}")]))
        (folder / 'guest-command.yml').write_text(yaml.safe_dump([
            fact(notify_guest_command="{{ '' if " + provider() + " in mute else 'send-' ~ " + provider() + " }}")]))
    # Consumers of the shared flow are replaced by recorders: each holds the providers whose
    # settings it carries now.
    consumers = work / 'consumers'
    consumers.mkdir()
    (consumers / 'gatus.yml').write_text(yaml.safe_dump([{'ansible.builtin.debug': {'msg': 'Gatus consumer: its own proof covers it'}}]))
    for name in ['kuma', 'pbs']:
        (consumers / f'{name}.yml').write_text(yaml.safe_dump([
            fact(**{name: "{{ (" + name + " + [_switch_notify_next.provider]) | unique if switch_action == 'apply' "
                    "else " + name + " | difference([_switch_notify_current.provider]) }}"})]))
    (consumers / 'guests.yml').write_text(yaml.safe_dump([
        fact(guests="{{ [_switch_notify_next.provider] }}")]))
    (consumers / 'kubernetes.yml').write_text(yaml.safe_dump([
        fact(jobs="{{ [_switch_notify_next.provider] }}")]))
    infra = {'domain': 'example.test',
             'notifications': {'provider': 'old', 'instance': 'ntfy', 'host': 'http://192.0.2.5',
                               'next': {'provider': 'new', 'instance': 'other', 'host': 'http://192.0.2.6'}}}
    variables = {'homelabinfra_infra': infra, 'homelabinfra_no_log': False,
                 'homelabinfra_notifications_provider_dir': str(providers),
                 'homelabinfra_switch_notifications_dir': str(consumers),
                 'delivery': {'old': True, 'new': True}, 'mute': [], 'published': [],
                 'kuma': ['old'], 'pbs': ['old'], 'guests': ['old'], 'jobs': ['old']}

    def run(name, tasks, extra=None, success=True):
        playbook = work / (name + '.yml')
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                           'vars': variables | (extra or {}), 'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                                env=ENV, text=True, capture_output=True)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout

    def stage(name):
        return {'ansible.builtin.include_tasks': SWITCH, 'vars': {'switch_notifications_stage': name}}

    move = [stage('prepare'), stage('guests'), stage('finish')]
    moved = {'ansible.builtin.assert': {'that': [
        "kuma == ['new'] and pbs == ['new'] and guests == ['new'] and jobs == ['new']",
        "published | unique == ['new:Notifications provider switch']",
        "homelabinfra_infra.notifications.provider == 'old'",
        "homelabinfra_infra.notifications.next.provider == 'new'",
        "homelabinfra_infra.notifications.host == 'http://192.0.2.5'"]}}
    output = run('full-and-repeat', [*move, moved, *move, moved], {'slot': 'notifications'})
    assert 'Promote notifications.next to notifications' in output
    print('ok a full move, then a second run, leaves the next provider alone in every consumer')

    run('refused', [{'block': [stage('prepare'), {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
        'rescue': [{'ansible.builtin.assert': {'that': [
            "'Notifications switch refused' in ansible_failed_result.msg",
            "'not delivered' in ansible_failed_result.msg",
            "guests == ['old'] and jobs == ['old']",
            "'old' in kuma and 'old' in pbs"]}}]}],
        {'slot': 'notifications', 'delivery': {'old': True, 'new': False}})
    print('ok a test notification that is not delivered refuses and leaves guests and Jobs on the current provider')

    run('mute', [{'block': [stage('prepare'), {'ansible.builtin.fail': {'msg': 'unexpected success'}}],
        'rescue': [{'ansible.builtin.assert': {'that': [
            "'cannot publish yet' in ansible_failed_result.msg",
            "kuma == ['old'] and pbs == ['old'] and published == []"]}}]}],
        {'slot': 'notifications', 'mute': ['new']})
    print('ok a next provider that cannot render a guest command refuses before any consumer changes')

    run('no-next', [stage('prepare')], {'slot': 'notifications', 'homelabinfra_infra': {
        'notifications': {'provider': 'old'}}}, False)
    run('other-slot', [{'ansible.builtin.include_tasks': SWITCH}], {'slot': 'mail'}, False)
    print('ok an absent notifications.next or unsupported slot refuses before any change')

    notify = {'notify_title': 'Deployed', 'notify_message': 'ok'}
    run('dual-publish', [{'ansible.builtin.include_tasks': NOTIFY, 'vars': notify},
        {'ansible.builtin.assert': {'that': [
            "published == ['old:Deployed', 'new:Deployed']",
            "notify_delivered | bool and notify_attempted | bool"]}}])
    run('next-undelivered-ignored', [{'ansible.builtin.include_tasks': NOTIFY, 'vars': notify},
        {'ansible.builtin.assert': {'that': [
            "published == ['old:Deployed', 'new:Deployed']", "notify_delivered | bool"]}}],
        {'delivery': {'old': True, 'new': False}})
    run('no-next-single', [{'ansible.builtin.include_tasks': NOTIFY, 'vars': notify},
        {'ansible.builtin.assert': {'that': ["published == ['old:Deployed']"]}}],
        {'homelabinfra_infra': {'notifications': {k: v for k, v in infra['notifications'].items() if k != 'next'}}})
    print('ok notify.yml publishes through both providers while next is set and judges only the current one')

# The real Kubernetes consumer against a stub `k3s kubectl`: only backup Secrets that
# already carry notify-command are patched, with the next provider's command.
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'bin').mkdir()
    providers = work / 'providers/new'
    providers.mkdir(parents=True)
    (providers / 'guest-command.yml').write_text(yaml.safe_dump([fact(notify_guest_command='send-new')]))
    providers = work / 'providers'
    stub = work / 'bin/k3s'
    stub.write_text(f'''#!/bin/sh
shift
if [ "$1" = get ]; then cat <<'JSON'
{{"items": [
 {{"metadata": {{"name": "app-backup", "namespace": "a"}}, "data": {{"notify-command": "b2xk"}}}},
 {{"metadata": {{"name": "other-backup", "namespace": "b"}}, "data": {{"pbs-password": "x"}}}},
 {{"metadata": {{"name": "app-config", "namespace": "a"}}, "data": {{"notify-command": "b2xk"}}}}]}}
JSON
else echo "$@" >> {work}/patched; fi
''')
    stub.chmod(0o755)
    (work / 'inventory.yml').write_text(yaml.safe_dump({'all': {'children': {'k8s_delegates': {'vars': {
        'ansible_connection': 'local', 'ansible_become': False}}}, 'hosts': {'localhost': {'ansible_connection': 'local'}}}}))
    nodes = [{'name': 'k3s-1', 'ip_address': '192.0.2.31'}]
    playbook = work / 'k8s.yml'
    playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': {
        'homelabinfra_no_log': False, 'homelabinfra_notifications_provider_dir': str(providers),
        'mute': [], 'homelabinfra_infra': {'kubernetes': {'nodes': nodes}, 'notifications': {
            'provider': 'old', 'next': {'provider': 'new', 'instance': 'other'}}}},
        'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/providers/switch-consumers/kubernetes.yml')}]}]))
    result = subprocess.run([str(ANSIBLE), '-i', str(work / 'inventory.yml'), str(playbook)],
                            env={**ENV, 'PATH': f"{work}/bin:{os.environ['PATH']}"}, text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    patched = (work / 'patched').read_text().splitlines()
    assert len(patched) == 1 and 'patch secret app-backup -n a' in patched[0], patched
    assert 'c2VuZC1uZXc=' in patched[0], patched
    print('ok the Kubernetes consumer patches only backup Secrets that carry a command')

# The real playbook's plays: a failed preflight must leave every guest and the final stage
# alone, and a failed guest must stop the run before the current provider is removed.
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    (work / 'ansible').symlink_to(ROOT / 'ansible', target_is_directory=True)
    (work / 'config/.generated').mkdir(parents=True)
    (work / 'config/infrastructure.yml').write_text('domain: example.test\n')
    (work / 'config/proxmox.yml').write_text('ansible:\n  ssh_user: switch-user\n')
    (work / 'config/.generated/facts.yml').write_text(yaml.safe_dump({
        'domain': 'example.test',
        'notifications': {'provider': 'old', 'instance': 'ntfy', 'host': 'http://192.0.2.5',
                          'next': {'provider': 'new', 'instance': 'other', 'host': 'http://192.0.2.6'}}}))
    for name in ['old', 'new']:
        folder = work / 'providers' / name
        folder.mkdir(parents=True)
        (folder / 'provider.yml').write_text('app: none\n')
        (folder / 'publish.yml').write_text(yaml.safe_dump([fact(
            notify_attempted=True, notify_delivered="{{ delivery[" + provider() + "] }}", notify_detail=200)]))
        (folder / 'guest-command.yml').write_text(yaml.safe_dump([fact(notify_guest_command='send')]))
    consumers = work / 'consumers'
    consumers.mkdir()
    (consumers / 'gatus.yml').write_text(yaml.safe_dump([{'ansible.builtin.debug': {'msg': 'Gatus consumer: its own proof covers it'}}]))
    for name in ['kuma', 'pbs', 'kubernetes']:
        (consumers / f'{name}.yml').write_text(yaml.safe_dump([
            {'ansible.builtin.debug': {'msg': f'CONSUMER {name} {{{{ switch_action | default("-") }}}}'}}]))
    (consumers / 'guests.yml').write_text(yaml.safe_dump([
        {'ansible.builtin.fail': {'msg': 'guest broke'}, 'when': "inventory_hostname == fail_guest | default('')"},
        {'ansible.builtin.debug': {'msg': 'GUEST moved {{ inventory_hostname }} as {{ ansible_user }}'}}]))
    (work / 'inventory.yml').write_text(yaml.safe_dump({'all': {'hosts': {'localhost': {'ansible_connection': 'local'}},
        'children': {'lab_managed': {'vars': {'ansible_connection': 'local', 'ansible_become': False},
                                      'hosts': {'guest-a': {}, 'guest-b': {}}}}}}))
    # A guest nothing answers on, as a stopped guest or one left from a destroyed lab.
    ghost = {'ansible_connection': 'ssh', 'ansible_host': '127.0.0.1', 'ansible_port': 1}

    def orchestrate(extra, success):
        variables = {'slot': 'notifications', 'homelabinfra_no_log': False,
                     'homelabinfra_notifications_provider_dir': str(work / 'providers'),
                     'homelabinfra_switch_notifications_dir': str(consumers),
                     'delivery': {'old': True, 'new': True}} | extra
        extra_file = work / 'extra.yml'
        extra_file.write_text(yaml.safe_dump(variables))
        result = subprocess.run([str(ANSIBLE), '-i', str(work / 'inventory.yml'), '-e', f'@{extra_file}',
                                 str(work / 'ansible/playbooks/maintenance/switch-provider.yml')],
                                env=ENV, text=True, capture_output=True, cwd=work)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout

    def inventory(**extra):
        (work / 'inventory.yml').write_text(yaml.safe_dump({'all': {'hosts': {'localhost': {'ansible_connection': 'local'}},
            'children': {'lab_managed': {'vars': {'ansible_connection': 'local', 'ansible_become': False},
                                          'hosts': {'guest-a': {}, 'guest-b': {}} | extra}}}}))

    output = orchestrate({}, True)
    assert 'GUEST moved guest-a as switch-user' in output, output
    assert 'CONSUMER kubernetes' in output and 'CONSUMER kuma remove' in output
    output = orchestrate({'delivery': {'old': True, 'new': False}}, False)
    assert 'GUEST moved' not in output and 'CONSUMER kubernetes' not in output and 'CONSUMER kuma remove' not in output
    assert 'CONSUMER kuma apply' in output
    output = orchestrate({'fail_guest': 'guest-b'}, False)
    assert 'CONSUMER kubernetes' not in output and 'CONSUMER kuma remove' not in output
    print('ok a failed preflight or a failed guest stops the later plays before anything is removed')

    inventory(ghost=ghost)
    output = orchestrate({}, True)
    assert 'GUEST moved guest-a' in output and 'GUEST moved guest-b' in output, output
    assert 'Skipped 1 unreachable guest(s): ghost' in output, output
    assert 'CONSUMER kuma remove' in output
    output = orchestrate({'fail_guest': 'guest-b'}, False)
    assert 'did not move' in output and 'guest-b' in output, output
    assert 'CONSUMER kubernetes' not in output and 'CONSUMER kuma remove' not in output
    print('ok an unreachable guest is skipped and named, and the others still move as the configured user')
