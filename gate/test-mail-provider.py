#!/usr/bin/env python3
"""Run resolve-mail.yml and the egress operation through the smtp provider and a fake one.

Guards against: resolve-mail.yml building wiring_mail itself instead of through the
provider's resolve.yml, smtp behavior changing, mail.next being used before a switch, and
a provider that lacks an operation passing silently. Needs the Ansible venv.
"""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from repo_root import ROOT

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}
RESOLVE = str(ROOT / 'ansible/tasks/mail/resolve-mail.yml')
MAIL = str(ROOT / 'ansible/tasks/providers/mail.yml')

SMTP = {'provider': 'smtp', 'host': 'relay.example.test', 'port': 587, 'encryption': 'starttls',
        'from_address': 'lab@example.test', 'from_name': 'Lab', 'username': 'lab',
        'password': 'placeholder'}


def run(work, name, infra, tasks, extra=None, success=True):
    playbook = work / (name + '.yml')
    playbook.write_text(yaml.safe_dump([{
        'hosts': 'localhost', 'gather_facts': False,
        'vars': {'homelabinfra_infra': {'domain': 'example.test', **infra},
                 'homelabinfra_no_log': False} | (extra or {}),
        'tasks': tasks}]))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                            env=ENV, text=True, capture_output=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    return result.stdout


def check(*conditions):
    return {'ansible.builtin.assert': {'that': list(conditions)}}


resolve = {'ansible.builtin.include_tasks': RESOLVE}
egress = {'ansible.builtin.include_tasks': MAIL, 'vars': {'mail_operation': 'egress'}}

with tempfile.TemporaryDirectory() as directory:
    work = Path(directory)
    # smtp alone: the real provider resolves, then names its egress.
    run(work, 'smtp', {'mail': SMTP}, [resolve, egress, check(
        'wiring_mail.enabled', "wiring_mail.provider == 'smtp'",
        "wiring_mail.host == 'relay.example.test'", "wiring_mail.port | string == '587'",
        "wiring_mail.encryption == 'starttls'", "wiring_mail.from_name == 'Lab'",
        "wiring_mail.password == 'placeholder'",
        "mail_egress.address == 'relay.example.test'", "mail_egress.port == '587'")])
    run(work, 'smtp-incomplete', {'mail': {**SMTP, 'password': ''}}, [resolve], success=False)
    run(work, 'none', {'mail': {'provider': 'none', 'host': 'ignored'}},
        [resolve, check('not wiring_mail.enabled', "wiring_mail.provider == 'none'")])
    run(work, 'absent', {}, [resolve, check('not wiring_mail.enabled')])
    # mail.next is ignored until a switch run asks for it.
    pending = {'mail': {**SMTP, 'next': {**SMTP, 'host': 'next.example.test'}}}
    run(work, 'next-ignored', pending, [resolve, check("wiring_mail.host == 'relay.example.test'")])
    run(work, 'next-used', pending, [resolve, check("wiring_mail.host == 'next.example.test'"),
        check("homelabinfra_infra.mail.host == 'relay.example.test'")],
        extra={'mail_target': 'next'})

    # A non-default estate keeps its own From identity on the pending endpoint.
    cfg = work / 'infrastructure.yml'
    cfg.write_text(yaml.safe_dump({'domain': 'example.test', 'domains': {
        'main': {'domain': 'example.test', 'default': True},
        'other': {'domain': 'other.test', 'mail': {'from_address': 'x@other.test',
                                                    'from_name': 'Other'}}}}))
    estate = {'app_config': {'routing': {'estate': 'other'}},
              'resolve_estate_config_file': str(cfg)}
    run(work, 'estate-next', pending, [resolve, check(
        "wiring_mail.host == 'next.example.test'", "wiring_mail.from_address == 'x@other.test'",
        "wiring_mail.from_name == 'Other'", "wiring_mail.password == 'placeholder'",
        "homelabinfra_infra.mail.host == 'relay.example.test'")],
        extra=estate | {'mail_target': 'next'})
    run(work, 'estate-current', pending, [resolve, check(
        "wiring_mail.host == 'relay.example.test'", "wiring_mail.from_address == 'x@other.test'")],
        extra=estate)

    # mailpit: host and port from the Deploy record, login from the Vaultwarden item.
    mailpit = {'mail': {'provider': 'mailpit', 'instance': 'mailpit', 'from_address': 'lab@example.test',
                        'from_name': 'Lab'},
               'apps': {'mailpit': {'provider': 'mailpit', 'instance': 'mailpit',
                                    'host': '192.0.2.25', 'port': 1025}}}
    vault = {'homelabinfra_vault': {'apps': {'mailpit': {'smtp_username': 'lab-smtp',
                                                         'smtp_password': 'placeholder'}}}}
    run(work, 'mailpit', mailpit, [resolve, egress, check(
        'wiring_mail.enabled', "wiring_mail.provider == 'mailpit'",
        "wiring_mail.host == '192.0.2.25'", "wiring_mail.port | string == '1025'",
        "wiring_mail.encryption == 'none'", "wiring_mail.from_address == 'lab@example.test'",
        "wiring_mail.username == 'lab-smtp'", "wiring_mail.password == 'placeholder'",
        "mail_egress.address == '192.0.2.25'", "mail_egress.port == '1025'")], extra=vault)
    out = run(work, 'mailpit-no-record', {'mail': mailpit['mail']}, [resolve], extra=vault,
              success=False)
    assert "Mailpit instance 'mailpit' has no Deploy record" in out and 'app=mailpit' in out, out
    run(work, 'mailpit-no-login', mailpit, [resolve], success=False)

    # A fake provider alone: resolve.yml is the only thing that sets wiring_mail.
    providers = work / 'providers'
    (providers / 'fake').mkdir(parents=True)
    (providers / 'fake' / 'provider.yml').write_text('app: none\n')
    (providers / 'fake' / 'resolve.yml').write_text(yaml.safe_dump([{'ansible.builtin.set_fact': {
        'wiring_mail': {'enabled': True, 'provider': 'fake', 'host': 'fake-host', 'port': 25,
                        'encryption': 'none', 'from_address': 'a@b', 'from_name': 'F',
                        'username': '', 'password': ''}}}]))
    fake = {'homelabinfra_mail_provider_dir': str(providers)}
    run(work, 'fake', {'mail': {'provider': 'fake'}},
        [resolve, check("wiring_mail.provider == 'fake'", "wiring_mail.host == 'fake-host'")],
        extra=fake)
    # It supplies no egress.yml, so asking for one fails naming the file.
    out = run(work, 'fake-egress', {'mail': {'provider': 'fake'}}, [resolve, egress],
              extra=fake, success=False)
    assert "no\n      'egress.yml'" in out or "egress.yml" in out, out

# The redeploy runs the repository's own lab-run from the root that load-caddy-route-configs
# discovers from the maintenance playbook's location.
task = yaml.safe_load((ROOT / 'ansible/tasks/providers/switch-mail-instance.yml').read_text())[0]
command = next(t for t in task['block'] if 'ansible.builtin.command' in t)['ansible.builtin.command']
for value in (command['argv'][0], command['chdir']):
    assert value.startswith('{{ _caddy_rebuild_repo_root }}/ansible'), value
    path = ROOT / value.replace('{{ _caddy_rebuild_repo_root }}/', '')
    assert path.exists(), path
playbook = ROOT / 'ansible/playbooks/maintenance/switch-provider.yml'
assert (playbook.parent / '../../scripts/lab-run.sh').resolve() == ROOT / 'ansible/scripts/lab-run.sh'
print('mail-provider: resolve and egress go through the selected provider')
