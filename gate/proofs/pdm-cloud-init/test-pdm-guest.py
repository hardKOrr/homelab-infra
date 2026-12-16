#!/usr/bin/env python3
"""Show that PDM is a cloud-init Debian guest under the guest bootstrap contract: Deploy is
the shared one (native-guest provisioning from a pinned cloud template, then guest
bootstrap), the install trusts only the pinned keyring hash and skips recommended packages,
no ISO path or `*-pdm` job survives, and the role's remote reconciliation, run for real
against a fake `proxmox-datacenter-manager-admin`, adds each declared remote, removes each
undeclared one and changes nothing on a repeat run."""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

APP = 'proxmox-datacenter-manager'
ROLE = ROOT / 'ansible/roles' / APP
defaults = yaml.safe_load((ROOT / f'ansible/vars/app-defaults/{APP}.yml').read_text())['proxmox_datacenter_manager_defaults']

# Deploy: the shim imports the shared playbook, which provisions natively and bootstraps.
shim = yaml.safe_load((ROOT / f'ansible/playbooks/apps/{APP}.yml').read_text())
assert len(shim) == 1 and shim[0]['ansible.builtin.import_playbook'] == 'deploy.yml' and shim[0]['vars'] == {'app': APP}
assert 'provision-native-guest.yml' in (ROOT / 'ansible/roles/_template-native/tasks/provision.yml').read_text()
assert 'guest-bootstrap.yml' in (ROOT / 'ansible/playbooks/apps/deploy.yml').read_text()
assert defaults['proxmox']['guest_type'] == 'vm' and defaults['proxmox']['cloud_template']['name'] == 'debian-13-pdm-cloud'
assert re.search(r'cloud\.debian\.org/images/cloud/trixie/\d{8}-\d+/', defaults['proxmox']['cloud_template']['image_url']), 'pin the template by snapshot'
assert defaults['hosting'] == {'method': 'native', 'supported': ['native-vm'], 'impossible': {}}

# The node firewall allow is opened before the role registers remotes: the hook runs in the
# provisioning play, after the native guest exists and before the guest play starts.
deploy = yaml.safe_load((ROOT / 'ansible/playbooks/apps/deploy.yml').read_text())
first = deploy[0]['tasks']
names_first = [t.get('name', '') for t in first]
provision_at = names_first.index('Provision or reuse the native guest')
hook_at = names_first.index("Run the role's deploy-provisioned hook")
assert provision_at < hook_at, 'the hook must follow guest provisioning'
assert deploy[0]['hosts'] == 'localhost' and 'Deploy on the guest' in deploy[1]['name']
assert 'deploy-provisioned' in json.dumps(first[hook_at])
assert (ROLE / 'tasks/deploy-provisioned.yml').read_text().count('host-firewall.yml') == 1
assert not (ROLE / 'tasks/deploy-wire.yml').exists(), 'remote access must not wait for the wiring play'

# Install: apt repository, pinned keyring hash checked before the repository is added.
repo = defaults['install']['repository']
assert repo['component'] == 'pdm-no-subscription' and re.fullmatch(r'[0-9a-f]{64}', repo['key_sha256'])
assert all(re.fullmatch(r'\d+\.\d+\.\d+', v) for v in defaults['install']['packages'].values())
install = yaml.safe_load((ROLE / 'tasks/install.yml').read_text())
names = [t.get('name', '') for t in install]
fetch = next(t for t in install if 'ansible.builtin.get_url' in t)
assert fetch['ansible.builtin.get_url']['checksum'] == 'sha256:{{ app_config.install.repository.key_sha256 }}'
sources = next(i for i, t in enumerate(install) if 'ansible.builtin.copy' in t and 'pdm.sources' in json.dumps(t))
assert install.index(fetch) < sources
package = next(t for t in install if 'ansible.builtin.apt' in t and 'packages' in json.dumps(t))
assert package['ansible.builtin.apt']['install_recommends'] is False

# Nothing of the ISO appliance or its dedicated jobs remains.
for gone in ('ansible/tasks/proxmox/create-installer-vm.yml', 'ansible/playbooks/maintenance/backup-pdm.yml',
             'ansible/playbooks/maintenance/restore-pdm.yml', 'ansible/playbooks/maintenance/remove-pdm.yml',
             'ansible/roles/pdm', 'rundeck/jobs/backup-pdm.yaml', 'rundeck/jobs/restore-pdm.yaml', 'rundeck/jobs/remove-pdm.yaml'):
    assert not (ROOT / gone).exists(), gone
actions = (ROOT / 'rundeck/app-actions.yml').read_text()
assert 'pdm_backup' not in actions and 'pdm_restore' not in actions
assert 'official-iso' not in json.dumps(defaults) and 'installer' not in defaults['proxmox']
for hook in ('backup', 'restore', 'remove-units', 'remove-native-data', 'deploy-prepare', 'deploy-provisioned'):
    assert (ROLE / f'tasks/{hook}.yml').is_file(), hook

# Remote reconciliation: run the role's own tasks against a fake admin CLI.
FAKE = r'''#!/usr/bin/env python3
import json, sys
state_path = sys.argv[0] + '.state'
state = json.load(open(state_path))
args = sys.argv[1:]
if args[:2] == ['remote', 'list']:
    print(json.dumps([{'id': r, 'authid': 'x', 'nodes': [], 'token': '', 'type': 'pve'} for r in state['remotes']]))
elif args[:2] == ['remote', 'add']:
    state['remotes'].append(args[args.index('--id') + 1])
    state['calls'].append(args)
elif args[:2] == ['remote', 'remove']:
    state['remotes'].remove(args[2])
    state['calls'].append(args)
elif args[:2] != ['remote', 'version']:
    sys.exit(2)
json.dump(state, open(state_path, 'w'))
'''
PLAY = '''- hosts: localhost
  gather_facts: false
  vars:
    pdm_admin: "{admin}"
    homelabinfra_vault: {{pdm-lab-pve: {{authid: "pdm@pve!lab", token: "tok-lab"}}, pdm-other: {{authid: "o@pve!x", token: "tok-other"}}}}
    app_config:
      remotes:
        - {{id: lab, type: pve, nodes: [pve1.example.internal], vaultwarden: {{item: homelab-infra/pdm-lab-pve, authid_field: authid, token_field: token}}}}
        - {{id: other, type: pbs, nodes: [pbs.example.internal], fingerprints: {{pbs.example.internal: "{fp}"}},
            vaultwarden: {{item: homelab-infra/pdm-other, authid_field: authid, token_field: token}}}}
  tasks:
    - ansible.builtin.include_tasks: {tasks}
'''
FINGERPRINT = ':'.join(['AB'] * 32)
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    admin = tmp / 'pdm-admin'
    admin.write_text(FAKE)
    admin.chmod(0o755)
    state = Path(str(admin) + '.state')
    state.write_text(json.dumps({'remotes': ['stale', 'lab'], 'calls': []}))
    playbook = tmp / 'play.yml'
    playbook.write_text(PLAY.format(admin=admin, fp=FINGERPRINT, tasks=ROLE / 'tasks/remotes.yml'))
    env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / 'ansible/ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(tmp / 'tmp'))
    ansible = Path(sys.executable).parent / 'ansible-playbook'
    if not ansible.is_file():
        ansible = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'

    def run():
        done = subprocess.run([str(ansible), '-i', 'localhost,', '-c', 'local', str(playbook)], env=env, cwd=ROOT / 'ansible', capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    run()
    result = json.loads(state.read_text())
    assert sorted(result['remotes']) == ['lab', 'other'], result
    removed = [c for c in result['calls'] if c[:2] == ['remote', 'remove']]
    added = [c for c in result['calls'] if c[:2] == ['remote', 'add']]
    assert [c[2] for c in removed] == ['stale'] and len(added) == 1 and added[0][added[0].index('--id') + 1] == 'other'
    assert added[0][added[0].index('--nodes') + 1] == f'hostname=pbs.example.internal,fingerprint={FINGERPRINT}'
    assert added[0][added[0].index('--token') + 1] == 'tok-other'
    second = run()
    assert json.loads(state.read_text())['calls'] == result['calls'], 'a repeat run changed the remotes'
    assert re.search(r'changed=0', second), second

print('pdm guest deploy, install pins and remote reconciliation ok')
