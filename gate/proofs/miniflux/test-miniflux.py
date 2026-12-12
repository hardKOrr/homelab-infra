#!/usr/bin/env python3
"""Exercise Miniflux admin retention, Compose escaping and named-database recovery inputs."""
import os
import sys
from pathlib import Path
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT
os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
init_plugin_loader()
ROLE = ROOT / 'ansible/roles/miniflux'
def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())
def render(value, context):
    return Templar(loader=DataLoader(), variables=context).template(value)
credentials = load('credentials.yml')
generate = credentials[0]['ansible.builtin.set_fact']
context = {'instance': 'fixture', 'homelabinfra_vault': {'apps': {}}}
fresh = render(generate, context)
assert fresh['_miniflux_admin_user'] == 'admin'
assert len(fresh['_miniflux_admin_password']) == 32
context['homelabinfra_vault']['apps']['fixture'] = {'admin_user': 'retained-owner', 'admin_password': 'retained$secret"value'}
reused = render(generate, context)
assert reused == {'_miniflux_admin_user': 'retained-owner', '_miniflux_admin_password': 'retained$secret"value'}
config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/miniflux.yml').read_text())['miniflux_defaults']
assert config['hosting']['supported'] == ['docker-lxc', 'docker-vm']
assert config['app']['database']['instance'] == 'postgresql-miniflux'
assert config['firewall']['egress'][0]['backend'] == 'database'
assert config['routing']['identity'] == 'catalog'
assert config['routing']['monitor_path'] == '/healthcheck'
config['app'].update(database_host='db.example', database_port=5432, database_user='fixture', database_password='test@:$ /')
context.update(reused, app_config=config, ansible_managed='managed', miniflux_fqdn='feeds.example.com')
compose = yaml.safe_load(render((ROLE / 'templates/docker-compose.yml.j2').read_text(), context))
assert list(compose['services']) == ['miniflux']
env = compose['services']['miniflux']['environment']
assert env['ADMIN_USERNAME'] == 'retained-owner'
assert env['ADMIN_PASSWORD'] == 'retained$$secret"value'
assert 'test%40%3A%24%20%2F' in env['DATABASE_URL']
assert env['BASE_URL'] == 'https://feeds.example.com/'
assert env['CREATE_ADMIN'] == env['RUN_MIGRATIONS'] == '1'
store = render(credentials[-1]['vars'], context)
assert store['vault_item_merge'] is True
assert store['vault_item_fields']['admin_password'] == reused['_miniflux_admin_password']
backup = next(t for t in load('backup.yml') if 'block' in t)['block'][0]['vars']
assert backup['pbs_client_stop_services'] == ['miniflux']
assert [a['name'] for a in backup['pbs_client_archives']] == ['database.pxar']
restore = load('restore.yml')[-1]['vars']
assert restore['recovery_swap_paths'] == []
assert restore['recovery_swap_database']['dump'] == 'database/miniflux.dump'
assert restore['recovery_swap_health_url'].endswith('/healthcheck')
assert restore['recovery_swap_replaced_hook'].endswith('/restore-replaced.yml')
assert restore['recovery_swap_rollback_hook'].endswith('/restore-rollback.yml')
apply_login = load('restore-login.yml')
for login in ({'admin_user': 'source-owner', 'admin_password': 'source-secret'},
              {'admin_user': 'target-owner', 'admin_password': 'target-secret'}):
    selected = render(apply_login[0]['vars'], {'restore_target': 'fixture', 'miniflux_restore_login': login})
    assert selected['vault_item_fields'] == login
    assert selected['vault_item_merge'] is True
assert load('restore-replaced.yml')[-1]['vars']['miniflux_restore_login'] == '{{ _miniflux_restore_source_login }}'
assert load('restore-rollback.yml')[0]['vars']['miniflux_restore_login'] == '{{ _miniflux_restore_target_login }}'
print('Miniflux credentials, runtime and recovery inputs: PASS')

# Execute the rendered setup: JSON boolean literals are invalid Python names.
for final in (False, True):
    context.update(drill_app_url='http://fixture', drill_app_headers={},
                   drill_canary_action='verify', drill_canary_id='fixture', drill_final=final)
    script = render((ROLE / 'templates/drill-canary.py.j2').read_text(), context)
    compile(script, '<miniflux-canary>', 'exec')
    setup = {}
    exec(script.split("me = api('/me')")[0], setup)
    assert setup['final'] is final
    assert setup['username'] == 'retained-owner'
print('Miniflux rendered API canary setup: PASS')
