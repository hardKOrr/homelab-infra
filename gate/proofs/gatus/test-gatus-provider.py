#!/usr/bin/env python3
"""Run the gatus monitoring provider's wire.yml, unwire.yml and count.yml on a local
directory standing in for the Gatus guest: create, no change on repeat, count, delete,
and the alert type from the notifications provider's gatus.yml."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

PROVIDERS = ROOT / 'ansible/tasks/providers'
PROVIDER = PROVIDERS / 'monitoring/gatus'
assert yaml.safe_load((PROVIDER / 'provider.yml').read_text()) == {'app': 'gatus'}
for operation in ('wire', 'unwire', 'count', 'status'):
    yaml.safe_load((PROVIDER / f'{operation}.yml').read_text())
for provider in ('ntfy', 'gotify'):
    yaml.safe_load((PROVIDERS / f'notifications/{provider}/gatus.yml').read_text())


def run(tmp, name, tasks, infra):
    file = PROVIDER / f'_{name}.yml'
    file.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                     'vars': {'homelabinfra_infra': infra, 'homelabinfra_no_log': False,
                                              'gatus_guest_connection': 'local'},
                                     'tasks': tasks}], sort_keys=False))
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'))
    try:
        return subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)
    finally:
        file.unlink()


def op(operation, extra=None, **vars):
    return [{'ansible.builtin.include_tasks': f'{operation}.yml', 'vars': dict(vars, **(extra or {}))}]


with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    config = tmp / 'config'
    config.mkdir()
    (config / 'other.yaml').write_text('endpoints:\n  - name: "other"\n    url: https://other.example/\n')
    monitoring = {'provider': 'gatus', 'instance': 'gatus', 'host': 'http://127.0.0.1:8071',
                  'address': '127.0.0.1', 'config_dir': str(config)}
    infra = {'monitoring': monitoring, 'notifications': {'provider': 'none'}}
    wire = dict(wiring_app_name='radarr', wiring_monitor_url='https://radarr.example/ping')

    result = run(tmp, 'wire', op('wire', **wire), infra)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'changed=1' in result.stdout
    endpoint = yaml.safe_load((config / 'radarr.yaml').read_text())['endpoints']
    assert len(endpoint) == 1 and endpoint[0]['name'] == 'radarr', endpoint
    assert endpoint[0]['url'] == 'https://radarr.example/ping' and 'alerts' not in endpoint[0], endpoint
    assert endpoint[0]['conditions'] == ['[STATUS] >= 200', '[STATUS] < 300'], endpoint

    first = (config / 'radarr.yaml').stat().st_mtime_ns
    result = run(tmp, 'wire', op('wire', **wire), infra)
    assert result.returncode == 0 and 'changed=0' in result.stdout, result.stdout
    assert (config / 'radarr.yaml').stat().st_mtime_ns == first

    # A drifted URL is replaced in the same file: still exactly one endpoint.
    result = run(tmp, 'wire', op('wire', **dict(wire, wiring_monitor_url='https://radarr.example/health')), infra)
    assert result.returncode == 0 and 'changed=1' in result.stdout, result.stdout
    assert yaml.safe_load((config / 'radarr.yaml').read_text())['endpoints'][0]['url'].endswith('/health')

    # An ntfy notifications provider adds that alert type to the endpoint.
    ntfy = dict(infra, notifications={'provider': 'ntfy', 'host': 'http://ntfy.example', 'topic': 'lab', 'token': 'tk_secret'})
    result = run(tmp, 'wire', op('wire', **dict(wire, wiring_app_name='sonarr')), ntfy)
    assert result.returncode == 0, result.stdout + result.stderr
    assert yaml.safe_load((config / 'sonarr.yaml').read_text())['endpoints'][0]['alerts'] == [{'type': 'ntfy'}]
    gotify = dict(infra, notifications={'provider': 'gotify', 'host': 'http://gotify.example', 'token': 'tk'})
    result = run(tmp, 'wire', op('wire', **dict(wire, wiring_app_name='lidarr')), gotify)
    assert yaml.safe_load((config / 'lidarr.yaml').read_text())['endpoints'][0]['alerts'] == [{'type': 'gotify'}]

    # TCP and ICMP monitors keep their type.
    result = run(tmp, 'wire', op('wire', wiring_app_name='db', wiring_monitor_url='10.0.0.5',
                                 wiring_monitor_type='port', wiring_monitor_port=5432), infra)
    assert yaml.safe_load((config / 'db.yaml').read_text())['endpoints'][0]['url'] == 'tcp://10.0.0.5:5432'

    # Count: exactly one for a wired app, none for an unwired one, -1 for an unreadable directory.
    def count(name, cfg=None):
        cfg_infra = dict(infra, monitoring=dict(monitoring, config_dir=str(cfg or config)))
        tasks = [{'ansible.builtin.set_fact': {'_cw_counts': {'monitor': 0}}}] + op('count', wiring_app_name=name) + [
            {'ansible.builtin.debug': {'msg': 'COUNT={{ _cw_counts.monitor }}'}}]
        result = run(tmp, 'count', tasks, cfg_infra)
        assert result.returncode == 0, result.stdout + result.stderr
        return int(result.stdout.split('COUNT=')[1].split('"')[0])
    assert (count('radarr'), count('absent'), count('other')) == (1, 0, 1), (count('radarr'), count('absent'))
    assert count('radarr', tmp / 'missing') == -1

    # Unwire deletes only that app's file, and again succeeds.
    for _ in range(2):
        result = run(tmp, 'unwire', op('unwire', wiring_app_name='radarr'), infra)
        assert result.returncode == 0, result.stdout + result.stderr
    assert not (config / 'radarr.yaml').exists()
    assert (config / 'other.yaml').exists() and (config / 'sonarr.yaml').exists()

    # A name that is not a plain file name never reaches the filesystem.
    result = run(tmp, 'unwire', op('unwire', wiring_app_name='../etc'), infra)
    assert result.returncode != 0
    # Another provider's registry entry is left alone.
    result = run(tmp, 'wire', op('wire', **wire), dict(infra, monitoring={'provider': 'uptime_kuma'}))
    assert result.returncode == 0 and not (config / 'radarr.yaml').exists()
# An address that is recorded but unavailable: wire records a degradation, unwire only warns,
# count answers -1; nothing aborts the run.
down = dict(infra, monitoring=dict(monitoring, address='127.0.0.1'))
os.environ['ANSIBLE_SSH_COMMON_ARGS'] = '-p 1 -o ConnectTimeout=3 -o BatchMode=yes'
def run_ssh(name, tasks):
    # gatus_guest_connection stays ssh: only the unreachable branch is under test.
    file = PROVIDER / f'_{name}.yml'
    file.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                     'vars': {'homelabinfra_infra': down, 'homelabinfra_no_log': False},
                                     'tasks': tasks}], sort_keys=False))
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'))
    try:
        return subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)
    finally:
        file.unlink()
with tempfile.TemporaryDirectory() as tmpdir2:
    tmp = Path(tmpdir2)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    result = run_ssh('wire', op('wire', **wire) + [{'ansible.builtin.debug': {'var': 'homelabinfra_degradations'}}])
    assert result.returncode == 0 and 'could not take the' in result.stdout, result.stdout + result.stderr
    result = run_ssh('unwire', op('unwire', wiring_app_name='radarr'))
    assert result.returncode == 0 and 'was left in place' in result.stdout, result.stdout + result.stderr
    result = run_ssh('count', [{'ansible.builtin.set_fact': {'_cw_counts': {'monitor': 0}}}] + op('count', wiring_app_name='radarr') + [
        {'ansible.builtin.debug': {'msg': 'COUNT={{ _cw_counts.monitor }}'}}])
    assert result.returncode == 0 and 'COUNT=-1' in result.stdout, result.stdout + result.stderr
assert 'touch' in (PROVIDER / 'unwire.yml').read_text()

# Switch Provider's Gatus consumer: apply keeps both alert types, remove leaves only the
# next one and rewrites every endpoint file, with no Deploy of any app.
CONSUMER = PROVIDERS / 'switch-consumers/gatus.yml'
with tempfile.TemporaryDirectory() as tmpdir3:
    tmp = Path(tmpdir3)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    cfg = tmp / 'config'
    cfg.mkdir()
    sw_infra = {'monitoring': dict(monitoring, config_dir=str(cfg)),
                'notifications': {'provider': 'ntfy', 'host': 'http://ntfy.example', 'topic': 'lab', 'token': 'tk_old',
                                  'next': {'provider': 'gotify', 'host': 'http://gotify.example', 'token': 'tk_new'}}}
    (cfg / 'app.yaml').write_text('endpoints:\n  - name: "app"\n    url: https://a.example/\n    alerts:\n      - type: "ntfy"\n')
    for action in ('apply', 'remove', 'remove'):
        file = PROVIDERS / '_switch.yml'
        file.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                         'vars': {'homelabinfra_infra': sw_infra, 'homelabinfra_no_log': False,
                                                  'gatus_guest_connection': 'local', 'switch_action': action},
                                         'tasks': [{'ansible.builtin.include_tasks': 'switch-consumers/gatus.yml'}]}]))
        env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'))
        try:
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)
        finally:
            file.unlink()
        assert result.returncode == 0, result.stdout + result.stderr
        alerting = yaml.safe_load((cfg / 'alerting.yaml').read_text())['alerting']
        endpoint = yaml.safe_load((cfg / 'app.yaml').read_text())['endpoints'][0]
        if action == 'apply':
            assert sorted(alerting) == ['gotify', 'ntfy'] and endpoint['alerts'] == [{'type': 'ntfy'}], alerting
        elif alerting.keys() == {'gotify'}:
            assert endpoint['alerts'] == [{'type': 'gotify'}] and alerting['gotify']['token'] == 'tk_new'
        else:
            raise AssertionError(alerting)
    assert 'changed=0' in result.stdout, 'a second remove changes nothing'

    # Same provider, another instance: prepare (apply) keeps the current settings, so a failed
    # test leaves Gatus on the current endpoint; only remove, after proof, moves to the next.
    same = dict(sw_infra, notifications={'provider': 'ntfy', 'host': 'http://a.example', 'topic': 'lab', 'token': 'tk_a',
                                         'next': {'provider': 'ntfy', 'host': 'http://b.example', 'topic': 'lab', 'token': 'tk_b'}})
    for action, expected in (('apply', 'http://a.example'), ('remove', 'http://b.example')):
        file = PROVIDERS / '_switch.yml'
        file.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                         'vars': {'homelabinfra_infra': same, 'homelabinfra_no_log': False,
                                                  'gatus_guest_connection': 'local', 'switch_action': action},
                                         'tasks': [{'ansible.builtin.include_tasks': 'switch-consumers/gatus.yml'}]}]))
        try:
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(file)], capture_output=True, text=True, env=env)
        finally:
            file.unlink()
        assert result.returncode == 0, result.stdout + result.stderr
        assert yaml.safe_load((cfg / 'alerting.yaml').read_text())['alerting']['ntfy']['url'] == expected, action

# History is SQLite on the mounted data path, which is the backed-up recovery unit.
role = ROOT / 'ansible/roles/gatus'
storage = yaml.safe_load((role / 'templates/storage.yaml.j2').read_text())['storage']
assert storage == {'type': 'sqlite', 'path': '/data/data.db'}
assert ':/data' in (role / 'templates/docker-compose.yml.j2').read_text()
assert 'storage.yaml.j2' in (role / 'tasks/main.yml').read_text()
print('gatus provider: create, no change, count, delete')

# An unconfigured monitoring slot belongs to Uptime Kuma; merely deploying Gatus
# must not replace its registry entry. Evaluate the real role defaults on localhost.
with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    defaults = yaml.safe_load((ROOT / 'ansible/roles/gatus/defaults/main.yml').read_text())
    for config, platform, pending in (({}, False, False),
            ({'monitoring': {'provider': 'gatus', 'instance': 'gatus'}}, True, False),
            ({'monitoring': {'next': {'provider': 'gatus', 'instance': 'gatus'}}}, False, True)):
        tasks = [{'ansible.builtin.set_fact': {'instance': 'gatus',
                  'homelabinfra_config': {'infrastructure': config}}},
                 {'ansible.builtin.assert': {'that': [
                     '(' + defaults['gatus_platform'][2:-2] + ') | bool == ' + str(platform).lower(),
                     '(' + defaults['gatus_next'][2:-2] + ') | bool == ' + str(pending).lower()]}}]
        result = run(tmp, 'selection', tasks, {})
        assert result.returncode == 0, result.stdout + result.stderr

# Exercise reload interruptions without treating an unreachable API as absence.
import ast
source = (ROOT / 'ansible/roles/gatus/templates/drill-canary.py.j2').read_text()
wait_source = source[source.index('def wait('):source.index("if action == 'fresh':")]
calls = iter([ConnectionResetError('reload'), ['canary']])
def reported_fixture():
    value = next(calls)
    if isinstance(value, Exception):
        raise value
    return value
import urllib.error
from types import SimpleNamespace
namespace = {'reported': reported_fixture, 'urllib': urllib,
             'time': SimpleNamespace(sleep=lambda _: None)}
exec(compile(ast.parse(wait_source), '<gatus-wait>', 'exec'), namespace)
namespace['wait'](True)
namespace['reported'] = lambda: (_ for _ in ()).throw(ConnectionResetError('reload'))
try:
    namespace['wait'](False)
except AssertionError:
    pass
else:
    raise AssertionError('An unavailable API must not prove endpoint absence')

# Legacy canonical credentials must not switch a Gatus deployment back to Kuma.
loader = yaml.safe_load((ROOT / 'ansible/tasks/load-user-vars.yml').read_text())
contract_task = next(t for t in loader if t.get('name') == 'Resolve the in-memory Vaultwarden contract')
next_task = next(t for t in loader if t.get('name') == 'Overlay the next monitoring credential onto its endpoint')
with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    legacy = {'provider': 'uptime_kuma', 'instance': 'old', 'host': 'http://old.example',
              'admin_user': 'admin', 'admin_password': 'fixture-password'}
    tasks = [{'ansible.builtin.set_fact': {
        '_luv_vault_snapshot': {'monitoring': legacy}, '_luv_vault_live': {},
        '_luv_generated_facts': {'monitoring': {'provider': 'gatus', 'host': 'http://gatus.example'}}}},
        {'ansible.builtin.set_fact': contract_task['ansible.builtin.set_fact'],
         'vars': {k: v for k, v in contract_task['vars'].items() if k in ('_luv_vault_runtime', '_luv_vault_combined')}},
        {'ansible.builtin.assert': {'that': [
            "homelabinfra_infra.monitoring.provider == 'gatus'",
            "homelabinfra_infra.monitoring.host == 'http://gatus.example'",
            "homelabinfra_infra.monitoring.admin_password == 'fixture-password'"]}},
        {'ansible.builtin.set_fact': {'homelabinfra_vault': {'monitoring-next': legacy},
         'homelabinfra_config': {'infrastructure': {}},
         'homelabinfra_infra': {'monitoring': {'next': {'provider': 'gatus', 'host': 'http://next.example'}}}}},
        {'ansible.builtin.set_fact': next_task['ansible.builtin.set_fact']},
        {'ansible.builtin.assert': {'that': [
            "homelabinfra_infra.monitoring.next.provider == 'gatus'",
            "homelabinfra_infra.monitoring.next.host == 'http://next.example'",
            "homelabinfra_infra.monitoring.next.admin_user == 'admin'"]}}]
    result = run(tmp, 'legacy', tasks, {})
    assert result.returncode == 0, result.stdout + result.stderr

# The PBS monitor must reach HTTPS on every hosting method, without a redirect loop.
pbs_defaults = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/pbs.yml').read_text())['pbs_defaults']
assert pbs_defaults['deploy']['upstream_scheme'] == 'https'
assert pbs_defaults['deploy']['upstream_tls_insecure_skip_verify'] is True
pbs_plays = yaml.safe_load((ROOT / 'ansible/playbooks/apps/pbs.yml').read_text())
pbs_wiring = next(p['vars'] for p in pbs_plays if 'wiring_upstream_scheme' in p.get('vars', {}))
assert pbs_wiring['wiring_upstream_scheme'] == '{{ _pbs_deploy_host.app_config.deploy.upstream_scheme }}'
assert pbs_wiring['wiring_upstream_tls_insecure_skip_verify'] == '{{ _pbs_deploy_host.app_config.deploy.upstream_tls_insecure_skip_verify }}'

# A first Deploy of a pending provider has no generated next entry yet.
with tempfile.TemporaryDirectory() as tmpdir:
    tmp = Path(tmpdir)
    (tmp / 'ansible.cfg').write_text('[defaults]\n')
    tasks = [{'ansible.builtin.set_fact': {
        'homelabinfra_config': {'infrastructure': {'monitoring': {'next': {'provider': 'uptime_kuma', 'instance': 'uptime-kuma'}}}},
        'homelabinfra_vault': {'monitoring-next': legacy}}},
        {'ansible.builtin.set_fact': next_task['ansible.builtin.set_fact'], 'when': next_task['when']},
        {'ansible.builtin.assert': {'that': [
            "homelabinfra_infra.monitoring.provider == 'gatus'",
            "homelabinfra_infra.monitoring.next.provider == 'uptime_kuma'",
            "homelabinfra_infra.monitoring.next.admin_password == 'fixture-password'"]}}]
    result = run(tmp, 'first_pending', tasks, {'monitoring': {'provider': 'gatus'}})
    assert result.returncode == 0, result.stdout + result.stderr
