#!/usr/bin/env python3
"""Reverse-proxy providers supply every operation, declare their bootstrap properties,
and no shared caller names the old wiring/unwiring files."""
from pathlib import Path
import sys

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                           if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

slot = ROOT / 'ansible/tasks/providers/reverse_proxy'
providers = sorted(p.name for p in slot.iterdir() if p.is_dir())
assert providers == ['caddy', 'nginx'], providers
for name in providers:
    for operation in ('provider', 'wire', 'unwire', 'count', 'rebuild', 'guest'):
        assert (slot / name / f'{operation}.yml').is_file(), (name, operation)
    for path in (slot / name).glob('*.yml'):
        yaml.safe_load(path.read_text())
caddy = yaml.safe_load((slot / 'caddy/provider.yml').read_text())
assert caddy['app'] == 'caddy' and caddy['acme_dns_provider'] == 'cloudflare'
assert caddy['first_owner_https'] is True
nginx = yaml.safe_load((slot / 'nginx/provider.yml').read_text())
assert nginx['app'] == 'none' and 'acme_dns_provider' not in nginx
assert 'reverse_proxy' not in yaml.safe_load(
    (ROOT / 'ansible/vars/providers.yml').read_text())['homelabinfra_provider_choices']
for old in ('wiring/caddy.yml', 'wiring/nginx.yml', 'unwiring/caddy.yml', 'unwiring/nginx.yml',
            'rebuild-caddy-routes.yml'):
    assert not (ROOT / 'ansible/tasks' / old).exists(), old
bootstrap = (ROOT / 'rundeck/bootstrap-rundeck.sh').read_text()
assert 'Reverse proxy ($(reverse_proxy_provider_choices))' in bootstrap
assert 'reverse_proxy_provider_property first_owner_https' in bootstrap
assert 'LAB_REVERSE_PROXY" = "caddy"' not in bootstrap
print('reverse-proxy provider seam: folders, metadata and callers hold')
