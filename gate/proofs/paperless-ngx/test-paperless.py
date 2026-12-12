#!/usr/bin/env python3
"""Exercise Paperless credential reuse, durable mount refusal and runtime/recovery inputs."""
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
ROLE = ROOT / 'ansible/roles/paperless-ngx'
def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())
def render(value, context):
    return Templar(loader=DataLoader(), variables=context).template(value)
steps = load('credentials.yml')
generate = next(t['ansible.builtin.set_fact'] for t in steps if '_paperless_secret_key' in t.get('ansible.builtin.set_fact', {}))
context = {'instance': 'fixture', 'homelabinfra_vault': {'apps': {}}}
fresh = render(generate, context)
assert fresh['_paperless_admin_user'] == 'admin'
assert len(fresh['_paperless_admin_password']) == 32
assert len(fresh['_paperless_secret_key']) == 64
stored = {k.removeprefix('_paperless_'): v for k, v in fresh.items()}
stored['admin_user'] = 'existing-owner'
context['homelabinfra_vault']['apps']['fixture'] = stored
reused = render(generate, context)
assert reused == {'_paperless_' + k: v for k, v in stored.items()}
config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/paperless-ngx.yml').read_text())['paperless_ngx_defaults']
guard = load('deploy-prepare.yml')[0]['ansible.builtin.assert']
assert render('{{ ' + guard['that'][1] + ' }}', {'app_config': config}) is False
config['media_storage']['mounts'] = [{'host': '/srv/documents/fixture', 'path': '/mnt/documents/fixture'}]
assert all(render('{{ ' + expr + ' }}', {'app_config': config}) for expr in guard['that'])
config['app'].update(database_host='db.example', database_port=5432, database_user='fixture', database_password='fixture-db')
context.update(reused, app_config=config, ansible_managed='managed', paperless_ngx_fqdn='paperless.example.com', homelabinfra_config={}, _paperless_redis_password='fixture-redis', _paperless_redis_backend={'host': 'redis.example', 'port': 6379}, _paperless_media_path='/mnt/documents/fixture', paperless_env_file='/opt/fixture/paperless.env')
env = render((ROLE / 'templates/paperless.env.j2').read_text(), context)
assert 'PAPERLESS_ADMIN_USER=existing-owner' in env
assert 'PAPERLESS_URL=https://paperless.example.com' in env
compose = yaml.safe_load(render((ROLE / 'templates/docker-compose.yml.j2').read_text(), context))
assert list(compose['services']) == ['paperless']
assert len(compose['services']['paperless']['volumes']) == 4
directories = next(t for t in load('main.yml') if 'ansible.builtin.file' in t)
assert directories['loop'] == ['', 'consume', 'media', 'data', 'export']
assert directories['ansible.builtin.file']['owner'] == '{{ app_config.media_storage.owner.uid }}'
assert render(directories['ansible.builtin.file']['mode'], {'item': ''}) == '0755'
assert render(directories['ansible.builtin.file']['mode'], {'item': 'media'}) == '0750'
backup = next(t for t in load('backup.yml') if 'block' in t)['block'][0]['vars']
assert backup['pbs_client_stop_services'] == ['paperless']
assert [a['name'] for a in backup['pbs_client_archives']] == ['database.pxar', 'media.pxar']
restore = next(t for t in load('restore.yml') if t.get('ansible.builtin.include_tasks', '').endswith('restore-swap.yml'))['vars']
assert restore['recovery_swap_database']['dump'] == 'database/paperless.dump'
assert restore['recovery_swap_paths'][0]['mount'] is True
print('Paperless credential reuse, mount guard, runtime templates and recovery contract: PASS')
