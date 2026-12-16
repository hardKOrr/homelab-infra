#!/usr/bin/env python3
"""Check Immich's container destinations against real guest paths before source access."""
import importlib.util
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

spec = importlib.util.spec_from_file_location('migrate_checks', ROOT / 'gate/test-migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BIN.mkdir()
roles = m.WORK / 'roles'
(roles / 'fixture/tasks').mkdir(parents=True)
production = yaml.safe_load((ROOT / 'ansible/roles/immich/tasks/migrate.yml').read_text())
bind = production[0]['block'][0]
(roles / 'fixture/tasks/migrate.yml').write_text(yaml.safe_dump([
    bind, {'ansible.builtin.set_fact': {'migrate_target_has_data': False}}]))
media = m.WORK / 'media'
(media / 'upload').mkdir(parents=True)
base = {'instance': 'fixture', 'migrate_role': 'fixture', 'immich_native': False,
        'app_config': {'media_storage': {'mounts': [{'path': str(media)}]}},
        'migrate_overwrite': False, 'migrate_backup_available': True}
check = m.include(m.TASKS / 'target-check.yml')
m.must_pass([check], base | {'migrate_paths': {'/source': '/data', '/photos': '/data/upload'}}, roles=roles)
for missing in ['/data/missing-canary-path', '/data2/missing-canary-path']:
    m.must_fail([check], base | {'migrate_paths': {'/source': missing}}, [missing], roles=roles)
# A native destination uses its own path; it cannot borrow a Docker bind mapping.
m.must_pass([check], base | {'immich_native': True, 'migrate_paths': {'/source': str(media)}}, roles=roles)
m.must_fail([check], base | {'immich_native': True,
                           'migrate_paths': {'/source': '/data/missing-canary-path'}},
            ['/data/missing-canary-path'], roles=roles)
# A previous Docker check must not leak a bind map into another hook on the same guest.
(roles / 'plain/tasks').mkdir(parents=True)
(roles / 'plain/tasks/migrate.yml').write_text(yaml.safe_dump([
    {'ansible.builtin.set_fact': {'migrate_target_has_data': False}}]))
plain = m.include(m.TASKS / 'target-check.yml', migrate_role='plain')
m.must_fail([check, plain], base | {'migrate_paths': {'/source': '/data/upload'}},
            ['paths that do not exist'], roles=roles)
print('migration container paths: mounted destinations pass; missing, boundary and stale mappings refuse PASS')
