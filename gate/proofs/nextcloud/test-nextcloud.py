#!/usr/bin/env python3
"""Exercise Nextcloud credential retention, mount guards, PHP settings and backup cleanup."""
import base64
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
init_plugin_loader()
ROLE = ROOT / 'ansible/roles/nextcloud'


def load(name):
    return yaml.safe_load((ROLE / 'tasks' / name).read_text())


def render(value, context):
    return Templar(loader=DataLoader(), variables=context).template(value)


config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/nextcloud.yml').read_text())['nextcloud_defaults']
guard = load('deploy-prepare.yml')[0]['ansible.builtin.assert']
assert not render('{{ ' + guard['that'][1] + ' }}', {'app_config': config})
assert 'media_storage.mounts' in guard['fail_msg']
config['media_storage']['mounts'] = [{'host': '/srv/files/fixture', 'path': '/mnt/files/fixture'}]
assert all(render('{{ ' + expr + ' }}', {'app_config': config}) for expr in guard['that'])
for field in ('host', 'path'):
    bad = copy.deepcopy(config)
    bad['media_storage']['mounts'][0][field] = 'relative/path'
    assert not all(render('{{ ' + e + ' }}', {'app_config': bad}) for e in guard['that'])

steps = load('credentials.yml')
generate = next(t['ansible.builtin.set_fact'] for t in steps if '_nextcloud_admin_password' in t.get('ansible.builtin.set_fact', {}))
context = {'instance': 'fixture', 'homelabinfra_vault': {'apps': {}}}
fresh = render(generate, context)
assert fresh['_nextcloud_admin_user'] == 'admin'
assert len(fresh['_nextcloud_admin_password']) == 32
stored = {'admin_user': 'existing-owner', 'admin_password': "existing$secret'\\\"", 'database_user': 'fixture', 'database_password': "db$'\\\""}
context['homelabinfra_vault']['apps']['fixture'] = stored
reused = render(generate, context)
assert reused == {'_nextcloud_admin_user': stored['admin_user'], '_nextcloud_admin_password': stored['admin_password']}
config['app'].update(database_host='db.example', database_port=5432, database_user='fixture', database_password=stored['database_password'])
context.update(reused, app_config=config, ansible_managed='managed', nextcloud_fqdn='files.example.com',
               nextcloud_media_path='/mnt/files/fixture', wiring_proxy_sources=['192.0.2.10', '192.0.2.11'],
               homelabinfra_infra={'databases': {'postgresql-nextcloud': {'host': 'db.example', 'port': 5432}}},
               _nextcloud_redis_backend={'host': 'redis.example', 'port': 6379}, _nextcloud_redis_password="redis$'\\\"")
compose = yaml.safe_load(render((ROLE / 'templates/docker-compose.yml.j2').read_text(), context))
assert list(compose['services']) == ['nextcloud']
assert compose['services']['nextcloud']['volumes'] == ['/mnt/files/fixture:/var/www/html']
assert compose['services']['nextcloud']['environment']['APACHE_DISABLE_REWRITE_IP'] == '1'
for enabled in (False, True):
    context['wiring_mail'] = {'enabled': enabled, 'host': 'smtp.example', 'port': 587, 'encryption': 'starttls',
                              'username': 'fixture', 'password': "smtp$'\\\"", 'from_address': 'files@example.com'}
    php = render((ROLE / 'templates/platform.config.php.j2').read_text(), context)
    settings = json.loads(base64.b64decode(re.search(r"base64_decode\('([^']+)'\)", php)[1]))
    assert settings['trusted_domains'] == ['files.example.com']
    assert settings['trusted_proxies'] == context['wiring_proxy_sources']
    assert settings['overwriteprotocol'] == 'https'
    assert settings['overwrite.cli.url'] == 'https://files.example.com'
    assert settings['memcache.local'] == settings['memcache.locking'] == r'\OC\Memcache\Redis'
    assert settings['memcache_customprefix'] == 'fixture'
    assert settings['redis']['password'] == context['_nextcloud_redis_password']
    assert settings['dbpassword'] == stored['database_password']
    assert not any(k in settings for k in ('instanceid', 'passwordsalt', 'secret', 'maintenance'))
    assert ('mail_smtphost' in settings) == enabled
    if enabled:
        assert settings['mail_smtppassword'] == context['wiring_mail']['password']
        assert settings['mail_smtpsecure'] == 'tls'
        assert settings['mail_domain'] == 'example.com'

main = load('main.yml')
install = next(t for t in main if t['name'].endswith('Install once with the retained admin login'))
for installed in (True, False):
    c = {'_nextcloud_status': {'stdout': json.dumps({'installed': installed})}}
    assert render('{{ ' + install['when'] + ' }}', c) == (not installed)
cron = next(t['ansible.builtin.cron'] for t in main if 'ansible.builtin.cron' in t)
assert config['firewall']['sends_mail'] is True
assert cron['minute'] == '*/5'
assert 'www-data nextcloud php -f cron.php' in cron['job']
restore = next(t for t in load('restore.yml') if t.get('ansible.builtin.include_tasks', '').endswith('restore-swap.yml'))['vars']
assert restore['recovery_swap_database']['dump'] == 'database/nextcloud.dump'
assert restore['recovery_swap_paths'][0]['mount'] is True
assert restore['recovery_swap_replaced_hook'].endswith('/restore-replaced.yml')
replacement = load('restore-replaced.yml')[0]['ansible.builtin.replace']
assert re.sub(replacement['regexp'], replacement['replace'], "'maintenance' => true,") == "'maintenance' => false,"

# Execute the production backup block with only its shared PBS upload substituted.
# The fake Docker binary records maintenance calls; a failed upload must still turn it off.
backup = load('backup.yml')
block = next(t for t in backup if 'block' in t)
shared = next(t for t in block['block'] if t.get('ansible.builtin.include_tasks', '').endswith('pbs-client-backup.yml'))
assert shared['vars']['pbs_client_stop_services'] == ['nextcloud']
assert [a['name'] for a in shared['vars']['pbs_client_archives']] == ['database.pxar', 'media.pxar']
with tempfile.TemporaryDirectory(prefix='nextcloud-proof-') as tmp:
    d = Path(tmp)
    (d / 'media').mkdir()
    (d / 'project').mkdir()
    docker = d / 'docker'
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NEXTCLOUD_CALLS"\n')
    docker.chmod(0o755)
    for fail in (False, True):
        calls = d / f'calls-{fail}'
        tasks = copy.deepcopy(backup)
        b = next(t for t in tasks if 'block' in t)
        upload = next(t for t in b['block'] if 'ansible.builtin.include_tasks' in t)
        b['always'].extend([
            {'name': 'Check private scratch cleanup', 'ansible.builtin.stat': {'path': '{{ _nextcloud_backup_scratch.path }}'}, 'register': 'scratch_after'},
            {'name': 'Require scratch removed', 'ansible.builtin.assert': {'that': 'not scratch_after.stat.exists'}},
        ])
        upload.clear()
        upload.update({'name': 'Fixture PBS upload', 'ansible.builtin.fail': {'msg': 'injected upload failure'}} if fail else
                      {'name': 'Fixture PBS upload', 'ansible.builtin.debug': {'msg': 'uploaded'}})
        play = [{'name': 'Exercise backup cleanup', 'hosts': 'localhost', 'gather_facts': False,
                 'environment': {'PATH': tmp + ':' + os.environ['PATH'], 'NEXTCLOUD_CALLS': str(calls)},
                 'vars': {'instance': 'fixture', 'homelabinfra_no_log': True,
                          'nextcloud_project_dir': str(d / 'project'),
                          'app_config': {**config, 'media_storage': {'mounts': [{'path': str(d / 'media')}] }},
                          'homelabinfra_infra': {'databases': {'postgresql-nextcloud': {'provider': 'postgresql', 'host': 'db.example', 'port': 5432}}, 'backups': {}},
                          'homelabinfra_vault': {'apps': {'fixture': stored}}}, 'tasks': tasks}]
        playfile = d / 'play.yml'
        playfile.write_text(yaml.safe_dump(play, sort_keys=False))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(playfile)], text=True, capture_output=True)
        assert result.returncode == (2 if fail else 0), result.stdout + result.stderr
        recorded = calls.read_text().splitlines()
        assert len(recorded) == 2 and recorded[0].endswith('--on') and recorded[1].endswith('--off'), recorded
print('Nextcloud credentials, mount guards, proxy/cache/mail rendering and backup success/failure cleanup: PASS')
