#!/usr/bin/env python3
"""The monitoring provider folder supplies every operation, the choices live only in the
folder names, and no shared caller names the old wiring/unwiring files."""
from pathlib import Path
import sys

import jinja2
import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                           if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

slot = ROOT / 'ansible/tasks/providers/monitoring'
assert sorted(p.name for p in slot.iterdir() if p.is_dir()) == ['gatus', 'uptime_kuma']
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
    # Deploy and Remove callers go through the dispatcher so both endpoints are reached.
    assert (f'providers/monitoring/' in text and f'/{operation}.yml' in text) or (
        'providers/monitoring.yml' in text and f'monitoring_operation: {operation}' in text), caller
    assert 'uptime-kuma.yml' not in text and "== 'uptime_kuma'" not in text, caller
# The platform Kuma is the instance monitoring.instance names: it owns the shared vault
# item and the registry key; any other instance keeps its own item. A nondefault name works.
_defaults = yaml.safe_load((ROOT / 'ansible/roles/uptime-kuma/defaults/main.yml').read_text())
def _platform(instance, monitoring, registry=None):
    # The authored selection (infrastructure.monitoring) decides; the registry never does.
    env = jinja2.Environment()
    config = {'infrastructure': {'monitoring': monitoring} if monitoring is not None else {}}
    return env.from_string(_defaults["uptime_kuma_platform"]).render(
        instance=instance, hostvars={'localhost': {'homelabinfra_config': config}},
        homelabinfra_infra={'monitoring': registry or {}}).strip()
assert _platform("uptime-kuma", None) == "True"
assert _platform("kuma-b", None) == "False"
# Fresh lab authored with kuma-b and an empty registry: kuma-b is the platform Kuma.
assert _platform("kuma-b", {"instance": "kuma-b"}) == "True"
assert _platform("uptime-kuma", {"instance": "kuma-b"}) == "False"
# A registry still naming the previous instance does not override the authored choice.
assert _platform("kuma-b", {"instance": "kuma-b"}, {"instance": "uptime-kuma"}) == "True"
assert _platform("uptime-kuma", {"instance": "kuma-b"}, {"instance": "uptime-kuma"}) == "False"
# A block without an instance keeps the default.
assert _platform("uptime-kuma", {"provider": "uptime_kuma"}) == "True"
# The instance monitoring.next names is the next provider: its own vault item and registry key.
def _next(instance, monitoring):
    env = jinja2.Environment()
    env.filters['bool'] = lambda v: str(v).lower() == 'true'
    ctx = dict(instance=instance, hostvars={'localhost': {'homelabinfra_config': {'infrastructure': {'monitoring': monitoring}}}},
               homelabinfra_infra={'monitoring': {'next': {'host': 'n'}}}, app_config={'app': {}})
    ctx['uptime_kuma_next'] = env.from_string(_defaults["uptime_kuma_next"]).render(**ctx).strip()
    ctx['uptime_kuma_platform'] = env.from_string(_defaults["uptime_kuma_platform"]).render(**ctx).strip()
    return ctx['uptime_kuma_next'], env.from_string(_defaults["uptime_kuma_vault_item"]).render(**ctx).strip()
_cfg = {"instance": "uptime-kuma", "next": {"instance": "kuma-b"}}
assert _next("kuma-b", _cfg) == ("True", "homelab-infra/monitoring-next")
assert _next("uptime-kuma", _cfg)[0] == "False"
print('monitoring provider seam: folder operations, one choice list, generic callers')
