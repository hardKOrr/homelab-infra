#!/usr/bin/env python3
"""The monitoring provider folder supplies every operation, the choices live only in the
folder names, and no shared caller names the old wiring/unwiring files."""
from pathlib import Path
import sys

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                           if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

slot = ROOT / 'ansible/tasks/providers/monitoring'
assert sorted(p.name for p in slot.iterdir() if p.is_dir()) == ['uptime_kuma']
for operation in ('provider', 'wire', 'unwire', 'count', 'status'):
    yaml.safe_load((slot / 'uptime_kuma' / f'{operation}.yml').read_text())
assert yaml.safe_load((slot / 'uptime_kuma/provider.yml').read_text()) == {'app': 'uptime-kuma'}
assert 'monitoring' not in yaml.safe_load(
    (ROOT / 'ansible/vars/providers.yml').read_text())['homelabinfra_provider_choices']
for old in ('wiring/uptime-kuma.yml', 'unwiring/uptime-kuma.yml'):
    assert not (ROOT / 'ansible/tasks' / old).exists(), old
for caller, operation in [('tasks/wiring/app.yml', 'wire'), ('playbooks/apps/deploy.yml', 'wire'),
                          ('tasks/removal/unwire.yml', 'unwire'), ('tasks/decommission/unwire.yml', 'unwire'),
                          ('playbooks/maintenance/remove-pdm.yml', 'unwire'),
                          ('tasks/maintenance/count-wiring.yml', 'count'),
                          ('playbooks/maintenance/status.yml', 'status')]:
    text = (ROOT / 'ansible' / caller).read_text()
    assert f'providers/monitoring/' in text and f'/{operation}.yml' in text, caller
    assert 'uptime-kuma.yml' not in text and "== 'uptime_kuma'" not in text, caller
print('monitoring provider seam: folder operations, one choice list, generic callers')
