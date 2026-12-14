#!/usr/bin/env python3
"""Exercise deploy-time image caching and rendered offline clients without a daemon."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repo_root import ROOT
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
import yaml

PINS = yaml.safe_load((ROOT / 'ansible/vars/pbs-client.yml').read_text())
DEFAULTS = PINS['pbs_client_defaults'].copy()
def tag(defaults):
    return defaults['image'].format(suite=defaults['suite'], version=defaults['suites'][defaults['suite']]['version'])
DEFAULTS['image'] = tag(DEFAULTS)
assert DEFAULTS['suite'] in DEFAULTS['image']
assert DEFAULTS['suites'][DEFAULTS['suite']]['version'] in DEFAULTS['image']
import copy
changed = copy.deepcopy(PINS['pbs_client_defaults'])
changed['suites'][changed['suite']]['version'] = '99.0-1'
assert tag(changed) != DEFAULTS['image']
assert not any('bookworm-curl' in p.read_text() for p in (ROOT / 'ansible/vars/app-defaults').glob('*.yml'))
script = (ROOT / 'ansible/tasks/backup/scripts/pbs-client.sh').read_text()
assert 'apt-get' not in script and 'curl -fsSL' not in script
assert '--pull=never' in script
assert script.index('docker image inspect') < script.index('exec "${docker[@]}"')

# Render the production Jobs with their current default client and an explicit override.
import importlib.util
spec = importlib.util.spec_from_file_location('recovery_image_proof', ROOT / 'gate/test-k8s-recovery-jobs.py')
shared = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shared)
archives = [{'name': 'data', 'claim': 'app-data'}]
for image in (DEFAULTS['image'], 'localhost/custom-pbs:test'):
    shared.CLIENT = DEFAULTS | {'image': image}
    _, cron = shared.backup_documents(archives, None)
    pod = cron['spec']['jobTemplate']['spec']['template']['spec']
    _, restore = shared.restore_pod('preview', archives, None)
    for container in pod['containers'] + restore:
        assert container['image'] == image
        assert container['imagePullPolicy'] == 'Never'
        assert 'apt-get' not in container['args'][0]
        assert 'curl -fsSL' not in container['args'][0]
    _, cron = shared.backup_documents(archives, {'image': 'postgres:16', 'dump': ':', 'env': {}}, stop=['app'])
    init = cron['spec']['jobTemplate']['spec']['template']['spec']['initContainers']
    assert [c['name'] for c in init] == ['check-client-image', 'dump']
    assert init[0]['image'] == image and init[0]['imagePullPolicy'] == 'Never'
    assert all('apt-get' not in c['args'][0] and 'apk add' not in c['args'][0] for c in init)

FAKE = '''#!/usr/bin/env python3
import json, os, pathlib, sys
r=pathlib.Path(os.environ['PBS_IMAGE_PROOF'])
a=sys.argv[1:]; engine=pathlib.Path(sys.argv[0]).name
with (r/'calls').open('a') as f: f.write(json.dumps([engine]+a)+'\\n')
def image(tag): return r/(engine+'-image-'+tag.replace('/','_').replace(':','_'))
if a[:2]==['image','inspect']: sys.exit(0 if image(a[2]).exists() else 1)
if a[:2]==['container','inspect']: sys.exit(0 if (r/('container-'+a[2])).exists() else 1)
if a[:2]==['container','create']:
 assert '--pull=never' in a and image(a[-1]).exists(), a
 (r/('container-'+a[a.index('--name')+1])).touch(); sys.exit(0)
if a[0]=='build':
 assert 'PBS_VERSION=' in ' '.join(a) and 'PBS_APT_SOURCE=' in ' '.join(a)
 assert (pathlib.Path(a[-1])/'Dockerfile').read_text().count('FROM ')==2
 image(a[a.index('--tag')+1]).touch()
elif a[0]=='save': pathlib.Path(a[a.index('--output')+1]).write_text('archive')
elif a[:3]==['ctr','images','import']: assert pathlib.Path(a[3]).read_text()=='archive'
elif a[:3]!=['ctr','images','list']: raise AssertionError(a)
'''
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    for binary in ('docker', 'podman', 'k3s'):
        p = root / binary
        p.write_text(FAKE)
        p.chmod(0o755)
    source = DEFAULTS | {'image': 'localhost/pbs-proof:' + root.name}
    # Every include executes production task files, rather than a model of their logic.
    prepare = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/backup/pbs-client-image.yml'),
               'vars': {'pbs_image_runtime': 'docker', 'pbs_image_source': source}}
    cluster = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/kubernetes/pbs-client-image.yml')}
    database_cluster = {**cluster, 'vars': {'k8s_pbs_prepare_database': True, 'k8s_recovery': {'database': {'image': 'postgres:16-alpine'}, 'stop': ['app']}}}
    # A restore may stop a database app whose original image cannot install Python.
    # It must never build the backup-only database-recovery target, even after a backup.
    restore_tasks = yaml.safe_load((ROOT / 'ansible/tasks/kubernetes/recovery-restore.yml').read_text())
    restore_prepare = next(t for t in restore_tasks if t.get('ansible.builtin.include_tasks') == 'pbs-client-image.yml')
    restore_cluster = {**cluster, 'vars': restore_prepare.get('vars', {}) | {
        'k8s_recovery': {'database': {'image': 'scratch:no-package-manager'}, 'stop': ['app']}}}
    backup_tasks = yaml.safe_load((ROOT / 'ansible/tasks/kubernetes/recovery-backup.yml').read_text())
    backup_block = next(t['block'] for t in backup_tasks if 'block' in t)
    backup_prepare = next(t for t in backup_block if t.get('ansible.builtin.include_tasks') == 'pbs-client-image.yml')
    assert backup_prepare['vars']['k8s_pbs_prepare_database'] is True
    resolve = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/backup/pbs-client-source.yml')}
    fixture = root / 'ansible'
    (fixture / 'tasks/backup').mkdir(parents=True)
    (fixture / 'vars').mkdir()
    (fixture / 'tasks/backup/pbs-client-source.yml').write_text((ROOT / 'ansible/tasks/backup/pbs-client-source.yml').read_text())
    bumped = copy.deepcopy(PINS)
    bumped['pbs_client_defaults']['suites'][DEFAULTS['suite']]['version'] = '99.0-1'
    (fixture / 'vars/pbs-client.yml').write_text(yaml.safe_dump(bumped))
    pin_bump = {'ansible.builtin.include_tasks': str(fixture / 'tasks/backup/pbs-client-source.yml'),
                'vars': {'app_config': {'backup': {'client': {}}}}}
    build_bump = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/backup/pbs-client-image.yml'),
                  'vars': {'pbs_image_runtime': 'docker', 'pbs_image_source': '{{ pbs_client_resolved }}'}}
    plays = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
              'environment': {'PATH': str(root) + ':' + os.environ['PATH'], 'PBS_IMAGE_PROOF': str(root)},
              'vars': {'app_config': {'backup': {'client': source}},
                       'k8s_recovery': {},
                       'homelabinfra_infra': {'kubernetes': {'nodes': [{'name': 'node-a'}, {'name': 'node-b'}]}},
                       **PINS},
              'tasks': [{'ansible.builtin.add_host': {'name': '{{ item }}', 'ansible_connection': 'local', 'ansible_become': False},
                         'loop': ['node-a', 'node-b']}, prepare, prepare,
                        {**prepare, 'vars': {'pbs_image_runtime': 'docker', 'pbs_image_source': source | {'image': source['image'] + '-new'}}},
                        resolve, cluster, cluster, database_cluster, database_cluster, restore_cluster,
                        {'ansible.builtin.assert': {'that': ["_k8s_pbs_database_image == ''"]}}, pin_bump,
                        {'ansible.builtin.assert': {'that': ["pbs_client_resolved.image.endswith('-99.0-1')",
                                                           "pbs_client_resolved.suites[pbs_client_resolved.suite].version == '99.0-1'"]}},
                        build_bump,
                        # A prebuilt custom override image is kept as is and retained, never rebuilt.
                        {'ansible.builtin.copy': {'dest': str(root / 'docker-image-custom_tools-pbs_1'), 'content': 'custom'}},
                        {**prepare, 'vars': {'pbs_image_runtime': 'docker', 'pbs_image_source': source | {'image': 'custom/tools-pbs:1'}}}]}]
    play = root / 'play.yml'
    play.write_text(yaml.safe_dump(plays))
    result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(play)], text=True, capture_output=True,
                            env=os.environ | {'ANSIBLE_ROLES_PATH': str(ROOT / 'ansible/roles')})
    if result.returncode:
        print(result.stdout[-9000:], result.stderr[-2000:])
        raise AssertionError('production image tasks failed')
    calls = [json.loads(l) for l in (root / 'calls').read_text().splitlines()]
    assert len([c for c in calls if c[:2] == ['docker', 'build']]) == 3, calls
    assert len([c for c in calls if c[:3] == ['docker', 'container', 'create']]) == 4, calls
    assert (root / 'docker-image-custom_tools-pbs_1').read_text() == 'custom'
    assert not any('custom/tools-pbs:1' in c for c in calls if c[:2] == ['docker', 'build']), calls
    assert len([c for c in calls if c[:2] == ['podman', 'build']]) == 2, calls
    assert len([c for c in calls if c[:2] == ['podman', 'save']]) == 2, calls
    assert len([c for c in calls if c[:4] == ['k3s', 'ctr', 'images', 'import']]) == 14, calls
    check = subprocess.run(['/bin/bash', str(ROOT / 'ansible/tasks/backup/scripts/pbs-client.sh'), 'check'],
                           env=os.environ | {'PATH': str(root) + ':' + os.environ['PATH'],
                                             'PBS_IMAGE_PROOF': str(root), 'PBS_CLIENT_RUNTIME': 'docker',
                                             'PBS_CLIENT_IMAGE': 'localhost/missing:proof'},
                           capture_output=True, text=True)
    assert check.returncode == 5 and 'localhost/missing:proof' in check.stderr and 'Deploy App' in check.stderr
    import hashlib
    archive = Path('/var/tmp/homelab-pbs-' + hashlib.sha256(source['image'].encode()).hexdigest() + '.tar')
    archive.unlink(missing_ok=True)
    # The file lookup drops the trailing newline.
    recipe = (ROOT / 'ansible/tasks/backup/Dockerfile.pbs-client').read_text().rstrip('\n')
    database_image = source['image'] + '-database-' + hashlib.sha256(('postgres:16-alpine' + recipe).encode()).hexdigest()
    # An image cached before the recipe changed carried the base-image-only tag; it is never reused.
    assert database_image != source['image'] + '-database-' + hashlib.sha256(b'postgres:16-alpine').hexdigest()
    assert any(database_image in ' '.join(c) for c in calls), 'database image tag lacks the build recipe'
    Path('/var/tmp/homelab-pbs-' + hashlib.sha256(database_image.encode()).hexdigest() + '.tar').unlink(missing_ok=True)
    assert not any('DATABASE_BASE_IMAGE=scratch:no-package-manager' in c for c in calls), calls
    assert any('DATABASE_BASE_IMAGE=postgres:16-alpine' in c and 'database-recovery' in c for c in calls)
print('PBS image: Docker caching, new tag, runner archive reuse, override and all-node imports passed')

for app, stop in [('bookstack', 'stop_bookstack'), ('wordpress', 'service stop'),
                  ('plane', 'stop_project'), ('open-webui', 'stop_service')]:
    body = (ROOT / f'ansible/roles/{app}/files/{app}-recovery').read_text().split('backup() {', 1)[1]
    assert body.index(' check') < body.index(stop), app

# The database-recovery stage installs whichever of python3 and curl its base image lacks:
# the restart helper needs the first and the notifications provider's command the second.
def database_recovery_run(present):
    stage = (ROOT / 'ansible/tasks/backup/Dockerfile.pbs-client').read_text().split('FROM ${PBS_BASE_IMAGE}')[0]
    command = stage[stage.index('RUN ') + 4:].replace('\\\n', '\n')
    with tempfile.TemporaryDirectory() as directory:
        bin_dir = Path(directory)
        for name in ('apt-get', 'rm', *present):
            (bin_dir / name).write_text('#!/bin/sh\ncase "$0" in *apt-get) echo "$@" >> "$CALLS";; esac\n')
            (bin_dir / name).chmod(0o755)
        result = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True,
                                env={'PATH': str(bin_dir), 'CALLS': str(bin_dir / 'calls')})
        calls = (bin_dir / 'calls').read_text() if (bin_dir / 'calls').exists() else ''
        return result.returncode, calls
code, calls = database_recovery_run(['python3'])
assert code == 0 and 'install' in calls and calls.rstrip().endswith('curl') and 'python3' not in calls, (code, calls)
code, calls = database_recovery_run([])
assert code == 0 and 'python3' in calls and 'curl' in calls, (code, calls)
code, calls = database_recovery_run(['python3', 'curl'])
assert code == 0 and calls == '', (code, calls)
print('database-recovery image installs a missing curl')
