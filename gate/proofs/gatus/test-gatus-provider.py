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
# History is SQLite on the mounted data path, which is the backed-up recovery unit.
role = ROOT / 'ansible/roles/gatus'
storage = yaml.safe_load((role / 'templates/storage.yaml.j2').read_text())['storage']
assert storage == {'type': 'sqlite', 'path': '/data/data.db'}
assert ':/data' in (role / 'templates/docker-compose.yml.j2').read_text()
assert 'storage.yaml.j2' in (role / 'tasks/main.yml').read_text()
print('gatus provider: create, no change, count, delete')
