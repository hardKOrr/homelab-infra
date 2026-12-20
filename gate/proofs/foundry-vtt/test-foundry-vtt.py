#!/usr/bin/env python3
"""Foundry VTT: Deploy refuses a missing account or license key before any download,
the Compose file carries the credentials and admin key, and the migrate hook keeps the
target's admin key and license."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repo_root import ROOT  # noqa: E402

ROLE = ROOT / 'ansible/roles/foundry-vtt'
config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/foundry-vtt.yml').read_text())['foundry_vtt_defaults']
assert config['hosting']['method'] == 'docker' and config['hosting']['supported'] == ['docker-vm']
assert config['routing']['identity'] == 'catalog'

# Missing field: credentials.yml fails naming it, before anything is stored or downloaded.
with tempfile.TemporaryDirectory() as tmp:
    play = Path(tmp) / 'play.yml'
    play.write_text(yaml.safe_dump([{
        'hosts': 'localhost', 'gather_facts': False,
        'vars': {'instance': 'fixture', 'foundry_vtt_vault_item': 'homelab-infra/apps/fixture',
                 'homelabinfra_vault': {'apps': {'fixture': {'foundry_username': 'u', 'foundry_password': 'p'}}}},
        'tasks': [{'ansible.builtin.include_tasks': str(ROLE / 'tasks/credentials.yml')}],
    }]))
    run = subprocess.run(['ansible-playbook', str(play), '-i', 'localhost,', '-c', 'local'],
                         capture_output=True, text=True)
    out = run.stdout + run.stderr
    assert run.returncode != 0 and 'lacks license_key' in out, out
    assert 'foundry_username' not in out.split('lacks', 1)[1].split('.', 1)[0], out

# Rendered Compose file.
context = {'app_config': config, 'instance': 'fixture', 'ansible_managed': 'fixture',
           'homelabinfra_config': {}, 'homelabinfra_infra': {'domain': 'example.test'},
           'foundry_vtt_fqdn': 'foundry-vtt.example.test',
           '_foundry_vtt_admin_key': 'k$ey',
           '_foundry_vtt_item': {'foundry_username': 'u', 'foundry_password': 'p', 'license_key': 'LIC'}}
context['app_config']['app']['data_path'] = '/opt/fixture/data'
compose = yaml.safe_load(Templar(loader=DataLoader(), variables=context).template(
    (ROLE / 'templates/docker-compose.yml.j2').read_text()))
service = compose['services']['foundry-vtt']
assert service['ports'] == ['30000:30000'] and service['volumes'] == ['/opt/fixture/data:/data']
assert service['hostname'] == 'fixture-foundry-vtt'
env = service['environment']
assert env['FOUNDRY_LICENSE_KEY'] == 'LIC' and env['FOUNDRY_ADMIN_KEY'] == 'k$$ey'
assert env['FOUNDRY_USERNAME'] == 'u' and env['FOUNDRY_PROXY_SSL'] == 'true'

# Migrate hook: Data and Config move, the target's options, license and admin key stay.
hook = (ROLE / 'tasks/migrate.yml').read_text()
for path in ('Config/options.json', 'Config/license.json', 'Config/admin.txt'):
    assert path in hook, path
assert 'migrate_keep_names: [Data, Config]' in hook
assert 'extra' in json.dumps(yaml.safe_load((ROOT / 'catalog/applications.yml').read_text())['applications']['foundry-vtt'])
print('foundry-vtt: PASS')

# A failed sign-in must not leave an unattended account retry loop.
shared = yaml.safe_load((ROLE.parents[1] / "tasks/stack/compose-deploy.yml").read_text())
health = next(t for t in shared if "rescue" in t)
stop, fail = health["rescue"]
assert stop["community.docker.docker_compose_v2"]["state"] == "stopped"
assert "compose_stop_on_health_failure" in stop["when"]
assert "ansible.builtin.fail" in fail
main = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
assert main[1]["vars"]["compose_stop_on_health_failure"] is True
