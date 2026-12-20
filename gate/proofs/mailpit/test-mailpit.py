#!/usr/bin/env python3
"""Render Mailpit's Compose file and SMTP login file: the sink accepts only the stored login."""
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

import yaml
from jinja2 import Environment, StrictUndefined

role = ROOT / 'ansible/roles/mailpit/templates'
defaults = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/mailpit.yml').read_text())['mailpit_defaults']
app = dict(defaults['app'], data_path='/opt/mailpit/data')
ctx = {'instance': 'mailpit', 'app_config': {'app': app}, 'homelabinfra_config': {},
       '_mailpit_smtp_username': 'mailpit', '_mailpit_smtp_password': 'secret-value'}
env = Environment(undefined=StrictUndefined)
compose = yaml.safe_load(env.from_string((role / 'docker-compose.yml.j2').read_text()).render(ctx))
service = compose['services']['mailpit']
environment = dict(item.split('=', 1) for item in service['environment'])
assert environment['MP_SMTP_AUTH_FILE'] == '/config/auth'
assert environment['MP_SMTP_AUTH_ALLOW_INSECURE'] == 'true'
assert service['ports'] == ['8025:8025', '1025:1025']
assert '/opt/mailpit/auth:/config/auth:ro' in service['volumes']
assert env.from_string((role / 'auth.j2').read_text()).render(ctx).strip() == 'mailpit:secret-value'
assert 'secret-value' not in yaml.safe_dump(compose)
assert defaults['routing']['identity'] == 'forward_auth'
print('mailpit: compose and SMTP login render as designed')
