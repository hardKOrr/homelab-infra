#!/usr/bin/env python3
"""Database engines are folders: the dispatcher reaches only providers/database/<engine>/, and
an app's `app.database.engines` refuses a backend of another engine before any change.

Runs ansible-playbook on localhost against the real providers/database.yml and
database/check-engines.yml, with a throwaway engine folder for the dispatch cases.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                           if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

TASKS = ROOT / 'ansible/tasks'
PLAYBOOK = os.environ.get('GATE_ANSIBLE_PLAYBOOK') or shutil.which('ansible-playbook')
ENGINES = TASKS / 'providers/database'


def play(tasks, extra=None):
    """Run tasks on localhost; return (rc, output)."""
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / 'play.yml'
        book.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                         'vars': extra or {}, 'tasks': tasks}]))
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'),
                   ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_NOCOLOR='1')
        result = subprocess.run([PLAYBOOK, '-i', 'localhost,', '-c', 'local', str(book)],
                                env=env, capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr


def check(config, registry=None):
    return play([{'ansible.builtin.include_tasks': str(TASKS / 'database/check-engines.yml'),
                  'vars': {'database_engines_app': 'n8n', 'database_engines_instance': 'n8n-a',
                           'database_engines_config': config}}],
                {'homelabinfra_infra': {'databases': registry or {}}})


# Each engine folder holds metadata and every operation; `_mysql-compatible` is not an engine.
for engine, label, script in (('postgresql', 'PostgreSQL', 'postgresql/database-client.sh'),
                              ('mysql', 'MySQL', '_mysql-compatible/database-client.sh'),
                              ('mariadb', 'MariaDB', '_mysql-compatible/database-client.sh')):
    meta = yaml.safe_load((ENGINES / engine / 'provider.yml').read_text())
    assert meta['app'] == engine and meta['label'] == label, meta
    assert (ENGINES / engine / meta['client_script']).resolve() == (ENGINES / script).resolve()
assert not (ENGINES / '_mysql-compatible/provider.yml').exists()
for path in (ENGINES / 'postgresql/database-client.sh', ENGINES / '_mysql-compatible/database-client.sh'):
    subprocess.run(['sh', '-n', str(path)], check=True)

# The dispatcher publishes an engine's metadata, and refuses a name that is no engine folder.
rc, out = play([{'ansible.builtin.include_tasks': str(TASKS / 'providers/database.yml'),
                 'vars': {'database_engine': 'mysql'}},
                {'ansible.builtin.assert': {'that': [
                    "database_engine_info.label == 'MySQL'",
                    "database_engine_info.dir is search('providers/database/mysql$')"]}}])
assert rc == 0, out
for name in ('oracle', '_mysql-compatible', ''):
    rc, out = play([{'ansible.builtin.include_tasks': str(TASKS / 'providers/database.yml'),
                     'vars': {'database_engine': name}}])
    assert rc != 0 and 'is not a database engine' in out, (name, out)

# A new engine is a folder: the shared dispatcher runs its operation without any edit, and
# names both engine and operation when the file is missing.
with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp) / 'newsql'
    folder.mkdir()
    (folder / 'provider.yml').write_text('app: newsql\nlabel: NewSQL\n')
    (folder / 'connection.yml').write_text(yaml.safe_dump([{'ansible.builtin.set_fact': {
        'database_engine_connection': {'server_version': '9', 'client_image': 'newsql:9'}}}]))
    dispatch = {'ansible.builtin.include_tasks': str(TASKS / 'providers/database.yml'),
                'vars': {'database_engine': 'newsql', 'database_operation': 'connection'}}
    rc, out = play([dispatch, {'ansible.builtin.assert': {
        'that': "database_engine_connection.client_image == 'newsql:9'"}}],
        {'homelabinfra_database_engine_dir': tmp})
    assert rc == 0, out
    dispatch['vars']['database_operation'] = 'drop'
    rc, out = play([dispatch], {'homelabinfra_database_engine_dir': tmp})
    assert rc != 0 and "'newsql' has no 'drop.yml'" in out, out

# An unsupported engine fails naming the app, the backend and the supported engines.
rc, out = check({'app': {'database': {'provider': 'mariadb', 'instance': 'mariadb-a',
                                      'engines': ['postgresql']}}})
assert rc != 0, out
assert 'n8n instance n8n-a: app.database names backend mariadb-a (mariadb), but n8n supports only postgresql' in ' '.join(out.split()), out
# The registered backend's own engine counts even when the request names a supported one.
rc, out = check({'app': {'database': {'provider': 'postgresql', 'instance': 'db-a',
                                      'engines': ['postgresql']}}},
                {'db-a': {'provider': 'mysql', 'host': 'h', 'port': 1}})
assert rc != 0 and 'mysql' in out, out
# A supported engine, an app without `engines`, and an app without a backend pass.
for config in ({'app': {'database': {'provider': 'postgresql', 'instance': 'db-a', 'engines': ['postgresql']}}},
               {'app': {'database': {'provider': 'mysql', 'instance': 'db-a'}}},
               {'app': {}}):
    rc, out = check(config, {'db-a': {'provider': config['app'].get('database', {}).get('provider', ''),
                                      'host': 'h', 'port': 1}})
    assert rc == 0, (config, out)

# Each app whose role asserted its engine before declares it now; Deploy, Backup App and
# Restore App run the check.
for app, engine in {'authentik': 'postgresql', 'forgejo': 'postgresql', 'hi-events': 'postgresql',
                    'immich': 'postgresql', 'litellm': 'postgresql', 'mautic': 'mariadb',
                    'mixpost': 'mariadb', 'n8n': 'postgresql', 'odoo': 'postgresql',
                    'plane': 'postgresql', 'miniflux': 'postgresql', 'nextcloud': 'postgresql',
                    'paperless-ngx': 'postgresql', 'wordpress': 'mariadb'}.items():
    defaults = yaml.safe_load((ROOT / f'ansible/vars/app-defaults/{app}.yml').read_text())
    assert next(iter(defaults.values()))['app']['database']['engines'] == [engine], app
for caller in ('tasks/hosting/validate-app.yml', 'playbooks/maintenance/backup-app.yml',
               'tasks/recovery/restore-app-load.yml'):
    assert 'database/check-engines.yml' in (ROOT / 'ansible' / caller).read_text(), caller
print('database-engine-seam: engines are folders and apps refuse unsupported engines')
