#!/usr/bin/env python3
"""Render the Authelia role's templates for a lab with and without platform mail, and check
the catalog entry and app defaults: the session cookie covers the estate domain, access
defaults to deny, the notifier is SMTP or a file, the SSO admin block is in both groups,
and Kubernetes is recorded as impossible."""
import sys
from pathlib import Path

import jinja2
import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

ROLE = ROOT / 'ansible/roles/authelia'
catalog = yaml.safe_load((ROOT / 'catalog/applications.yml').read_text())['applications']['authelia']
assert (catalog['root'], catalog['category'], catalog['scope']) == ('Platform', 'Access and Identity', 'estate')

defaults = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/authelia.yml').read_text())['authelia_defaults']
assert defaults['hosting']['method'] == 'docker' and defaults['hosting']['supported'] == ['docker-vm']
assert 'kubernetes' in defaults['hosting']['impossible'] and defaults['routing']['identity'] == 'none'
assert defaults['app']['default_policy'] == 'one_factor'

env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROLE / 'templates'), keep_trailing_newline=True)
env.filters['comment'] = lambda text: '# ' + text
env.filters['bool'] = bool
env.filters['to_json'] = lambda value: __import__('json').dumps(value)


def render(name, mail):
    return env.get_template(name).render(
        ansible_managed='managed', instance='authelia', homelabinfra_config={'timezone': 'UTC'},
        homelabinfra_infra={'domain': 'lab.example.com'}, app_config={'app': defaults['app'], 'routing': defaults['routing']},
        wiring_mail=mail, authelia_admin_user='admin', _authelia_hash='$argon2id$v=19$x',
        _authelia_session_secret='s$1', _authelia_storage_key='k', _authelia_jwt_secret='j')


off = {'enabled': False}
on = {'enabled': True, 'host': 'smtp.example.com', 'port': 587, 'encryption': 'starttls',
      'from_address': 'lab@example.com', 'from_name': 'Lab', 'username': 'lab', 'password': 'p$w'}
cfg_off = yaml.safe_load(render('configuration.yml.j2', off))
cfg_on = yaml.safe_load(render('configuration.yml.j2', on))
assert cfg_off['access_control'] == {'default_policy': 'deny'}
assert cfg_off['session']['cookies'][0]['domain'] == 'lab.example.com'
assert cfg_off['notifier'] == {'filesystem': {'filename': '/config/notification.txt'}}
assert cfg_on['notifier']['smtp']['address'] == 'submission://smtp.example.com:587'
assert cfg_on['server']['endpoints']['authz']['forward-auth']['implementation'] == 'ForwardAuth'
cookie = cfg_off['session']['cookies'][0]
assert cookie.get('default_redirection_url') != cookie['authelia_url'], 'Authelia rejects a redirect equal to authelia_url'
assert cfg_off['storage']['local']['path'] == '/config/db.sqlite3'

compose_on = yaml.safe_load(render('docker-compose.yml.j2', on))['services']['authelia']
compose_off = yaml.safe_load(render('docker-compose.yml.j2', off))['services']['authelia']
assert compose_on['environment']['AUTHELIA_SESSION_SECRET'] == 's$$1'
assert 'AUTHELIA_NOTIFIER_SMTP_PASSWORD' in compose_on['environment']
assert 'AUTHELIA_NOTIFIER_SMTP_PASSWORD' not in compose_off['environment']

admin = yaml.safe_load('users:\n' + render('admin-user.yml.j2', off))['users']['admin']
assert admin['groups'] == ['homelab-users', 'homelab-admins'] and admin['password'].startswith('$argon2id')
print('authelia deploy templates and defaults ok')
