#!/usr/bin/env python3
"""Regression: #1236 lab Backup's image keeper blocked fresh-guest recovery Remove.

Execute the cleanup's Docker calls; unrelated or live containers must remain for the
unchanged last-container destruction guard. Repeated cleanup is a no-op.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('keeper', ROOT / 'ansible/tasks/backup/scripts/pbs-retainer-remove.py')
keeper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keeper)
image = 'localhost/homelab-pbs-client:fixture'
owned = {'Name': '/homelab-pbs-retain-' + hashlib.sha1(image.encode()).hexdigest(),
         'Config': {'Image': image, 'Entrypoint': ['/bin/true']},
         'State': {'Status': 'created'}, 'Mounts': [], 'HostConfig': {}}
containers = {'keeper': owned}
for key, section, field, value in [
    ('other-name', None, 'Name', '/another-app'),
    ('wrong-hash', 'Config', 'Image', 'another-image'),
    ('command', 'Config', 'Entrypoint', ['/bin/sh']),
    ('running', 'State', 'Status', 'running'),
    ('exited', 'State', 'Status', 'exited'),
    ('volume', None, 'Mounts', [{'Type': 'volume'}]),
    ('bind', 'HostConfig', 'Binds', ['/data:/data']),
    ('mount', 'HostConfig', 'Mounts', [{'Target': '/data'}]),
]:
    fixture = copy.deepcopy(owned)
    (fixture[section] if section else fixture)[field] = value
    containers[key] = fixture
removed = []
def docker(argv, **kwargs):
    assert kwargs['check'] and kwargs['capture_output']
    if argv[1] == 'ps':
        assert '--all' in argv and '--quiet' in argv
        result = '\n'.join(containers)
    elif argv[1:3] == ['container', 'inspect']:
        result = json.dumps([containers[argv[3]]])
    else:
        assert argv[1:3] == ['container', 'rm'] and len(argv) == 4
        removed.append(argv[3])
        del containers[argv[3]]
        result = ''
    return SimpleNamespace(stdout=result)
assert keeper.clean(docker) == 1 and removed == ['keeper']
assert keeper.clean(docker) == 0 and len(containers) == 8
# Query/inspect failures must propagate before any destruction can be considered.
def failed(*args, **kwargs):
    raise RuntimeError('docker failed')
try:
    keeper.clean(failed)
    raise AssertionError('query failure was ignored')
except RuntimeError:
    pass
print('PBS keeper cleanup: exact inert identity only, unrelated containers retained, repeat and query failure PASS')
