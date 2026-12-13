#!/usr/bin/env python3
"""Exercise metadata bootstrap, folder discovery and runner intake without a live lab."""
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

ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
ENV = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')}


def play(tasks):
    return {'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks}


def run_plays(path, plays, success=True):
    path.write_text(yaml.safe_dump(plays))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(path)],
                            env=ENV, capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    return result.stdout


with tempfile.TemporaryDirectory() as tmp:
    directory = Path(tmp)
    (directory / 'apps').mkdir()
    shutil.copy(ROOT / 'ansible/playbooks/provider.yml', directory / 'provider.yml')
    # A standalone fake slot proves no DNS or provider name is embedded in bootstrap.
    providers = directory / 'providers'
    for name, app in [('external', 'none'), ('managed', 'fixture-app')]:
        target = providers / 'fake-slot' / name
        target.mkdir(parents=True)
        (target / 'provider.yml').write_text(yaml.safe_dump({'app': app}))
    (directory / 'apps/deploy.yml').write_text(yaml.safe_dump([play([
        {'ansible.builtin.assert': {'that': ["app == 'fixture-app'", "instance == 'chosen-instance'"]}},
        {'ansible.builtin.set_fact': {'deployed': True}},
    ])]))
    for name, expected in [('managed', True), ('external', False), ('none', False)]:
        run_plays(directory / 'play.yml', [
            play([{'ansible.builtin.set_fact': {
                'deployed': False,
                'homelabinfra_config': {'infrastructure': {'fake-slot': {
                    'provider': name, 'instance': 'chosen-instance'}}}}}]),
            {'import_playbook': 'provider.yml', 'vars': {
                'provider_slot': 'fake-slot', 'providers_dir': str(providers)}},
            play([{'ansible.builtin.assert': {'that': [f'deployed == {expected}']}}]),
        ])
    # Discovery uses folders, not a literal list. Validate estate overrides as well.
    dns = directory / 'dns'
    dns.mkdir()
    (dns / 'new-provider').mkdir()
    (dns / 'README.md').write_text('Not a provider')
    validation = {'ansible.builtin.include_tasks': str(ROOT / 'ansible/tasks/validate-providers.yml'),
                  'vars': {'homelabinfra_dns_provider_dir': str(dns)}}
    for service, accepted in [({'dns': {'provider': 'new-provider'}}, True),
                              ({'dns': {'provider': 'none'}}, True),
                              ({'dns': {'provider': 'README.md'}}, False),
                              ({'domains': {'test': {'dns': {'provider': 'unknown'}}}}, False)]:
        run_plays(directory / 'validate.yml', [play([
            {'ansible.builtin.set_fact': {'provider_services': service}}, validation,
        ])], accepted)
    script = (ROOT / 'rundeck/bootstrap-rundeck.sh').read_text()
    functions = script[script.index('dns_provider_app()'):script.index('# Optional mail intake')]
    prompt_start = script.index('  ask LAB_DNS ')
    prompt_end = script.index('  ask LAB_BACKUP_PATH', prompt_start)
    prompts = script[prompt_start:prompt_end]
    # Execute the real functions and intake block against a fake runner checkout.
    runner = directory / 'runner'
    slot = runner / 'ansible/tasks/providers/dns'
    slot.mkdir(parents=True)
    for name, metadata in [('external', {'app': 'none'}),
                           ('managed', {'app': 'fixture-app'}),
                           ('extra', {'app': 'fixture-app', 'prompts': [
                               {'key': 'port', 'prompt': 'API port', 'default': '8080'}]})]:
        (slot / name).mkdir()
        (slot / name / 'provider.yml').write_text(yaml.safe_dump(metadata))
    harness = '''set -euo pipefail
in_ct() { "$@"; }
ask() { printf 'ASK %s %s\\n' "$1" "$2"; [ -n "${!1:-}" ] || printf -v "$1" '%s' "${3:-}"; }
ask_secret() { printf 'SECRET %s\\n' "$1"; printf -v "$1" '%s' 'fixture'; }
die() { exit 1; }
'''
    for name in ('external', 'managed', 'unknown', 'extra'):
        result = subprocess.run(['bash', '-c', harness + functions + prompts +
                                 'printf "APP=%s\\nPROPS=%s\\n" "$LAB_DNS_APP" "$LAB_DNS_PROPERTIES"'],
                                env={**os.environ, 'LAB_DNS': name, 'CT_GW': '192.0.2.1',
                                     'REPO_DIR': str(runner), 'VENV_DIR': str(ANSIBLE.parent.parent),
                                     'NONINTERACTIVE': '1'}, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        output = result.stdout
        assert 'none | external | extra | managed' in output, output
        assert ('ASK LAB_DNS_HOST' in output) == (name == 'external'), output
        assert ('SECRET LAB_DNS_API_KEY' in output) == (name == 'external'), output
        assert ('APP=fixture-app' in output) == (name in ('managed', 'extra')), output
        if name == 'extra':
            assert 'port: "8080"' in output, output
print('dns-provider-seam: metadata bootstrap, discovery and runner prompts passed')
