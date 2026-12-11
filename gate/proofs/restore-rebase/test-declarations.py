#!/usr/bin/env python3
"""Check migrated app facts and both restore rebase lint failures (#1186)."""
import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path
import yaml
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

spec = importlib.util.spec_from_file_location('rebase_check', ROOT / 'gate/check-restore-rebase.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)
expected = {}
for app in ('bazarr deemix frigate home-assistant jellyfin jellyseerr qbittorrent sabnzbd '
            'sonarr radarr lidarr prowlarr slskd tautulli').split():
    expected[app] = {'key': 'config_path'}
for app in ('actual-budget maintainerr omada-controller').split():
    expected[app] = {'key': 'data_path'}
for app in ('hi-events mixpost n8n observability wordpress').split():
    expected[app] = {'key': 'data_path', 'instance': True}
expected['odoo'] = {'key': 'filestore_path', 'prefix': '/opt/odoo/', 'instance': True}
for app, declaration in expected.items():
    defaults = yaml.safe_load((ROOT / f'ansible/vars/app-defaults/{app}.yml').read_text())
    assert defaults[app.replace('-', '_') + '_defaults']['recovery']['rebase'] == declaration, app
assert not checker.check(ROOT)
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / 'gate').mkdir()
    shutil.copy(ROOT / 'gate/structure.yml', root / 'gate/structure.yml')
    defaults = root / 'ansible/vars/app-defaults'
    defaults.mkdir(parents=True)
    hook = root / 'ansible/roles/bazarr/tasks/restore-config.yml'
    hook.parent.mkdir(parents=True)
    hook.write_text('- ansible.builtin.include_tasks: ../../../tasks/recovery/rebase-target-path.yml\n')
    assert any('declare recovery.rebase' in e for e in checker.check(root))
    hook.write_text('- ansible.builtin.set_fact: {restore_app_config: {}}\n')
    shutil.copy(ROOT / 'ansible/vars/app-defaults/bazarr.yml', defaults / 'bazarr.yml')
    assert any('bazarr: recovery.rebase conflicts' in e for e in checker.check(root))
print('ok   23 migrated declarations and redundant/conflicting hook lint failures')
