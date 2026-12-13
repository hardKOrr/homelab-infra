#!/usr/bin/env python3
"""Execute the recovery canary: reject lost/altered state and preserve unrelated entries."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

init_plugin_loader()
template = (ROOT / 'ansible/roles/adguard-home/templates/drill-canary.py.j2').read_text()
other = {'domain': 'unrelated.invalid', 'answer': '192.0.2.1'}
state = {'rewrites': [other], 'rules': ['||unrelated.invalid^']}


def urlopen(request, timeout):
    assert request.headers['Authorization'] == 'Basic YWRtaW46c2VjcmV0'
    path = request.full_url.split('/control/')[1]
    data = json.loads(request.data) if request.data else None
    if path == 'rewrite/list':
        result = state['rewrites'] or None
    elif path == 'filtering/status':
        result = {'user_rules': state['rules'] or None}
    elif path == 'rewrite/add':
        state['rewrites'].append(dict(data, enabled=True))
        result = None
    elif path == 'rewrite/delete':
        state['rewrites'] = [item for item in state['rewrites'] if any(item[key] != value for key, value in data.items())]
        result = None
    elif path == 'filtering/set_rules':
        state['rules'] = data['rules']
        result = None
    else:
        assert path == 'status'
        result = {}
    return io.BytesIO(json.dumps(result).encode())


with tempfile.TemporaryDirectory() as temp:
    def run(action, final=False):
        context = dict(drill_app_url='http://fixture', drill_app_headers={},
                       homelabinfra_vault={'apps': {'adguard-home': {
                           'admin_user': 'admin', 'admin_password': 'secret'}}},
                       instance='adguard-home', drill_canary_id='fixture',
                       drill_canary_action=action, drill_final=final)
        script = Templar(loader=DataLoader(), variables=context).template(template)
        script = script.replace("Path('/tmp/' + name + '.json')", "Path(" + repr(temp) + ") / (name + '.json')")
        with patch('urllib.request.urlopen', urlopen):
            exec(compile(script, '<adguard-canary>', 'exec'), {})

    run('fresh')
    state.update(rewrites=[], rules=[])
    run('fresh')
    state.update(rewrites=[other], rules=['||unrelated.invalid^'])
    run('create')
    saved = copy.deepcopy(state)
    run('verify')
    for field in ('rewrites', 'rules'):
        for corrupt in ('missing', 'altered'):
            state.clear()
            state.update(copy.deepcopy(saved))
            if corrupt == 'missing':
                state[field].pop()
            elif field == 'rewrites':
                state[field][-1]['answer'] = '192.0.2.124'
            else:
                state[field][-1] += '$important'
            try:
                run('verify')
            except AssertionError as error:
                assert 'differs' in str(error)
            else:
                raise AssertionError('Corrupted canary was accepted')
    state.clear()
    state.update(copy.deepcopy(saved))
    run('verify', final=True)
    assert state == {'rewrites': [other], 'rules': ['||unrelated.invalid^']}
    run('fresh')
print('AdGuard recovery canary positive, corruption and cleanup checks: PASS')
