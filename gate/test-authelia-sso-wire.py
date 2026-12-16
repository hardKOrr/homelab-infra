#!/usr/bin/env python3
"""Run the real authelia SSO provider operations (wire, unwire, count) against a temporary
data path: create, no change, count and delete of an app's access rule.

Guards against: a rule rendered more than once, a restart when nothing changed, a delete
that touches another app's rule, a default policy that is ignored, and an OIDC app that
changes anything before it is refused. Needs the Ansible venv.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'


def play(work, calls, policy='one_factor'):
    data = work / 'data'
    tasks = [{'ansible.builtin.set_fact': {
        'homelabinfra_infra': {'domain': 'example.test', 'sso': {
            'provider': 'authelia', 'instance': 'authelia', 'host': 'http://192.0.2.9:9091',
            'address': '127.0.0.1', 'config_dir': str(data), 'project_dir': str(work),
            'default_policy': policy}},
        'authelia_guest_connection': 'local', '_cw_counts': {},
        'authelia_restart_argv': ['sh', '-c', 'echo restart >> "$1"', 'restart', str(work / 'restarts')],
        'authelia_health_argv': ['true'], 'homelabinfra_no_log': False}}]
    for operation, extra in calls:
        tasks.append({'ansible.builtin.include_tasks': f'ansible/tasks/providers/sso/authelia/{operation}.yml',
                      'vars': extra})
        if operation == 'count':
            tasks.append({'ansible.builtin.debug': {'msg': 'COUNT {{ _cw_counts.sso_application }} {{ _cw_counts.sso_provider }}'}})
    book = work / 'play.yml'
    book.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks}]))
    return subprocess.run(
        [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(book)], cwd=work,
        env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg'), 'ANSIBLE_NOCOLOR': '1'},
        capture_output=True, text=True)


def rules(work):
    return yaml.safe_load((work / 'data/access-rules.yml').read_text())['access_control']['rules']


def restarts(work):
    path = work / 'restarts'
    return len(path.read_text().split()) if path.exists() else 0


def app(name, domain, **more):
    return {'wiring_app_name': name, 'wiring_domain': domain, 'wiring_identity_mode': 'forward_auth', **more}


with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    shutil.copytree(ROOT / 'ansible', work / 'ansible', symlinks=True)
    (work / 'data').mkdir()
    (work / 'data/access-rules.yml').write_text('access_control:\n  rules: []\n')

    def run(calls, **kwargs):
        result = play(work, calls, **kwargs)
        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1500:]
        return result.stdout

    out = run([('count', {'wiring_app_name': 'authelia', 'wiring_identity_mode': 'none'})])
    assert 'COUNT 0 0' in out, out[-1500:]

    run([('wire', app('sonarr', 'sonarr.example.test', wiring_auth_group='homelab-users'))])
    assert rules(work) == [{'domain': 'sonarr.example.test', 'policy': 'one_factor',
                            'subject': [['group:homelab-users']]}], rules(work)
    assert restarts(work) == 1

    run([('wire', app('sonarr', 'sonarr.example.test', wiring_auth_group='homelab-users'))])
    assert len(rules(work)) == 1 and restarts(work) == 1, 'an unchanged rule restarted Authelia'

    run([('wire', app('deemix', 'deemix.example.test', wiring_auth_group='homelab-users', wiring_auth_users=['admin']))])
    by_domain = {r['domain']: r for r in rules(work)}
    assert by_domain['deemix.example.test']['subject'] == [['group:homelab-admins']], by_domain
    assert len(by_domain) == 2 and restarts(work) == 2

    run([('wire', app('sonarr', 'sonarr.example.test', wiring_auth_group='homelab-users'))], policy='two_factor')
    assert {r['policy'] for r in rules(work)} == {'two_factor'}, rules(work)
    assert restarts(work) == 3

    run([('wire', {'wiring_app_name': 'jellyfin', 'wiring_identity_mode': 'catalog'})])
    assert len(rules(work)) == 2 and restarts(work) == 3, 'catalog mode created something'

    before = (work / 'data/access-rules.yml').read_text()
    refused = play(work, [('wire', {'wiring_app_name': 'immich', 'wiring_domain': 'immich.example.test',
                                    'wiring_identity_mode': 'oidc'})])
    assert refused.returncode != 0 and 'immich' in refused.stdout and 'oidc' in refused.stdout, refused.stdout[-1500:]
    assert (work / 'data/access-rules.yml').read_text() == before and restarts(work) == 3

    out = run([('count', {'wiring_app_name': 'sonarr'}), ('count', {'wiring_app_name': 'ghost'}),
               ('count', {'wiring_app_name': 'jellyfin', 'wiring_identity_mode': 'catalog'})])
    assert 'COUNT 1 1' in out and 'COUNT 0 0' in out and 'COUNT 1 0' in out, out[-1500:]

    run([('unwire', {'wiring_app_name': 'sonarr'})])
    assert [r['domain'] for r in rules(work)] == ['deemix.example.test'] and restarts(work) == 4
    run([('unwire', {'wiring_app_name': 'sonarr'})])
    assert restarts(work) == 4, 'deleting a missing rule restarted Authelia'
    run([('unwire', {'wiring_app_name': 'deemix'})])
    assert rules(work) == [{'domain_regex': '^.*$', 'policy': 'deny'}] and restarts(work) == 5

print('authelia-sso-wire: create, repeat, count and delete leave one rule per app and restart only on change')
