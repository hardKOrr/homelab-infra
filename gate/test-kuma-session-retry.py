#!/usr/bin/env python3
"""Regression: expired Kuma calls retry once and never strand Remove (#1289)."""
from pathlib import Path
import subprocess
import tempfile
import yaml

ROOT = Path(__file__).resolve().parents[1]
for retry_fails in (False, True):
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        (target / 'call.yml').write_bytes((ROOT / 'ansible/tasks/kuma/call.yml').read_bytes())
        attempt = [
            {'set_fact': {'attempts': '{{ attempts | int + 1 }}', 'kuma_call_ok': False}},
            {'fail': {'msg': 'Session ID unknown'},
             'when': 'attempts | int == 1' if not retry_fails else True},
            {'set_fact': {'kuma_call_ok': True}},
        ]
        (target / 'call-attempt.yml').write_text(yaml.safe_dump(attempt))
        (target / 'open-session.yml').write_text(yaml.safe_dump([
            {'set_fact': {'sessions': '{{ sessions | int + 1 }}', 'kuma_session_ready': True}}
        ]))
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'attempts': 0, 'sessions': 0, 'kuma_call_event': 'deleteMonitor'}, 'tasks': [
                {'include_tasks': 'call.yml'},
                {'assert': {'that': ['attempts | int == 2', 'sessions | int == 1',
                                    'not kuma_call_ok' if retry_fails else 'kuma_call_ok']}},
            ]}]
        (target / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local',
                                 str(target / 'play.yml')], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
print('Kuma expired-session retry and continued removal: PASS')
