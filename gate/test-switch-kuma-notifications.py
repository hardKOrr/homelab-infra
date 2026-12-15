#!/usr/bin/env python3
"""Execute the Kuma switch consumer: add the next channel, then remove the current one."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import yaml
from repo_root import ROOT

with tempfile.TemporaryDirectory() as temporary:
    directory = Path(temporary)
    tasks = yaml.safe_load((ROOT / 'ansible/tasks/providers/switch-consumers/kuma.yml').read_text())
    block = tasks[0]['block']
    block[0]['ansible.builtin.include_vars']['file'] = str(ROOT / 'ansible/vars/uptime-kuma.yml')
    session = directory / 'session.yml'
    session.write_text(yaml.safe_dump([{'ansible.builtin.set_fact': {
        'kuma_session_ready': True,
        'kuma_session_frames': "{{ ['42' ~ (['notificationList', channels] | to_json)] }}"}}]))
    settings = directory / 'settings.yml'
    settings.write_text(yaml.safe_dump([{'ansible.builtin.set_fact': {'notify_kuma_settings': {'type': 'fixture'}}}]))
    call = directory / 'call.yml'
    call.write_text(yaml.safe_dump([
        {'ansible.builtin.set_fact': {'channels': "{{ channels + [kuma_call_args[0] | combine({'id': 2})] }}", 'kuma_call_ok': True},
         'when': "kuma_call_event == 'addNotification'"},
        {'ansible.builtin.set_fact': {'channels': "{{ channels | rejectattr('id', 'equalto', kuma_call_args[0] | int) | list }}"},
         'when': "kuma_call_event == 'deleteNotification'"}]))
    block[1]['ansible.builtin.include_tasks'] = str(session)
    block[4]['block'][0]['ansible.builtin.include_tasks'] = str(settings)
    block[4]['block'][1]['ansible.builtin.include_tasks'] = str(call)
    block[5]['ansible.builtin.include_tasks'] = str(call)
    consumer = directory / 'consumer.yml'
    consumer.write_text(yaml.safe_dump(tasks))
    for current, pending in [('ntfy', 'gotify'), ('gotify', 'ntfy')]:
        play = directory / 'play.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'homelabinfra_infra': {'notifications': {'provider': current}, 'monitoring': {
                'provider': 'uptime_kuma', 'host': 'http://localhost', 'admin_user': 'fixture', 'admin_password': 'fixture'}},
            '_switch_notify_current': {'provider': current}, '_switch_notify_next': {'provider': pending},
            'channels': [{'name': 'homelab-infra ' + current, 'id': 1}]}, 'tasks': [
            {'ansible.builtin.include_tasks': str(consumer), 'vars': {'switch_action': 'apply'}},
            {'ansible.builtin.assert': {'that': ["channels | map(attribute='name') | sort | list == ['homelab-infra gotify', 'homelab-infra ntfy']"]}},
            {'ansible.builtin.include_tasks': str(consumer), 'vars': {'switch_action': 'remove'}},
            {'ansible.builtin.assert': {'that': ["channels | length == 1", "channels[0].name == 'homelab-infra " + pending + "'"]}}
        ]}]))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)], capture_output=True, text=True,
                                env=dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg')))
        assert result.returncode == 0, result.stdout + result.stderr
print('Kuma switches retain the new channel in both directions')
