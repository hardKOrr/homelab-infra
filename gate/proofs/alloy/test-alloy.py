#!/usr/bin/env python3
"""Render isolated guest sources and execute collector convergence with mocked OS actions."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
TASK = ROOT / 'ansible/tasks/bootstrap/configure-alloy.yml'
TEMPLATE = ROOT / 'ansible/templates/alloy.alloy.j2'
ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
LOGS = {'provider': 'loki', 'push_url': 'http://logs.internal.example:3100/loki/api/v1/push'}


def render_cases():
    for kind in ('plain', 'docker', 'k3s'):
        text = Templar(loader=DataLoader(), variables={
            '_alloy_logs': LOGS, '_alloy_docker': kind == 'docker',
            'inventory_hostname': 'guest-' + kind,
        }).template(TEMPLATE.read_text())
        assert f'host = "guest-{kind}"' in text
        assert 'source = "journal"' in text
        assert ('loki.source.docker' in text) == (kind == 'docker')
        assert '"__meta_docker_container_name"' in text if kind == 'docker' else True
        assert 'source = "kubernetes"' in text
        pattern = re.search(r'expression = "(.*)"', text)[1]
        match = re.search(pattern, '/var/log/pods/apps_demo-abc_1234/server/0.log')
        assert match.groupdict() == {'namespace': 'apps', 'pod': 'demo-abc', 'container': 'server'}
        assert 'stage.cri {}' in text
        assert LOGS['push_url'] in text
        binary = os.environ.get('ALLOY_BINARY')
        if binary:
            with tempfile.NamedTemporaryFile(suffix='.alloy', mode='w') as out:
                out.write(text)
                out.flush()
                result = subprocess.run([binary, 'validate', out.name], capture_output=True, text=True)
                assert result.returncode == 0, (kind, result.stdout, result.stderr)
        print(f'PASS isolated {kind} configuration')



def fresh_docker_guests():
    tasks = yaml.safe_load(TASK.read_text())
    configured = next(t for t in tasks if t['name'] == 'Alloy | Configure registered log shipping')
    template_task = next(t for t in configured['block'] if 'ansible.builtin.template' in t)
    for playbook in ('apps/deploy', 'apps/caddy', 'apps/pbs', 'docker/create-docker-host'):
        plays = yaml.safe_load((ROOT / f'ansible/playbooks/{playbook}.yml').read_text())
        bootstrap = next(t for p in plays for t in p.get('tasks', [])
                         if t.get('ansible.builtin.import_tasks') == '../../tasks/guest-bootstrap.yml')
        for method in ('docker', 'native'):
            app = {'hosting': {'method': method}}
            variables = {'app_config': app, 'hostvars': {'localhost': {'app_config': app}},
                         '_alloy_socket': {'stat': {'exists': False}}}
            templar = Templar(loader=DataLoader(), variables=variables)
            variables.update(templar.template(bootstrap.get('vars', {})))
            enabled = Templar(loader=DataLoader(), variables=variables).template(template_task['vars']['_alloy_docker'])
            expected = method == 'docker' or playbook == 'docker/create-docker-host'
            assert enabled == expected, (playbook, method, enabled)
            variables.update({'_alloy_docker': enabled, '_alloy_logs': LOGS, 'inventory_hostname': 'new-guest'})
            rendered = Templar(loader=DataLoader(), variables=variables).template(TEMPLATE.read_text())
            assert ('loki.source.docker "guest"' in rendered) == expected, (playbook, method)
        print(f'PASS fresh Docker detection before socket exists: {playbook}')


def shared_repository():
    shared = yaml.safe_load((TASK.parent / 'grafana-repository.yml').read_text())
    prereq = next(i for i, t in enumerate(shared) if 'gpg' in t.get('ansible.builtin.apt', {}).get('name', []))
    repository = next(i for i, t in enumerate(shared) if 'ansible.builtin.apt_repository' in t)
    assert prereq < repository
    assert shared[0]['ansible.builtin.file']['path'].endswith('/homelab-grafana.list')
    for path in (TASK, ROOT / 'ansible/roles/observability/tasks/native-install.yml'):
        assert 'grafana-repository.yml' in path.read_text()
        assert 'ansible.builtin.apt_repository:' not in path.read_text()
    print('PASS minimal guests install GPG before shared source; Grafana and Alloy share Signed-By')


def convergence():
    with tempfile.TemporaryDirectory() as directory:
        d = Path(directory)
        plugins = d / 'plugins'
        plugins.mkdir()
        # Exercise the real task conditions and state expressions without mutating the host.
        plugin = '''from ansible.plugins.action import ActionBase
import json, os
class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        a = self._task.args
        with open(os.environ['ALLOY_CALLS'], 'a') as f:
            f.write(json.dumps({'module': self._task.action, 'args': a}) + '\\n')
        if task_vars.get('inventory_hostname') == 'guest-unreachable' and self._task.action == 'file':
            return {'unreachable': True, 'msg': 'fixture: guest SSH unavailable'}
        if self._task.action == 'command': return {'changed': False, 'stdout': 'fpr:::::::::B53AE77BADB630A683046005963FA27710458545:'}
        r = {'changed': os.environ.get('ALLOY_CHANGED') == '1'}
        if self._task.action.endswith('stat'): r.update(changed=False, stat={'exists': True})
        if self._task.action.endswith('service_facts'): r.update(changed=False, ansible_facts={'services': {'alloy.service': {}}})
        return r
'''
        modules = ('file', 'get_url', 'apt_repository', 'apt', 'stat', 'template', 'copy', 'systemd', 'service_facts', 'command')
        for module in modules:
            (plugins / (module + '.py')).write_text(plugin)
        # Short names select test action plugins; task semantics remain unchanged.
        source = TASK.read_text()
        shared = (TASK.parent / 'grafana-repository.yml').read_text()
        source = source.replace('      ansible.builtin.include_tasks: grafana-repository.yml', '      ansible.builtin.include_tasks: ' + str(d / 'grafana-repository.yml'))
        for module in modules:
            shared = shared.replace('ansible.builtin.' + module + ':', module + ':')
            source = source.replace('ansible.builtin.' + module + ':', module + ':')
        (d / 'grafana-repository.yml').write_text(shared)
        (d / 'tasks.yml').write_text(source)
        for case in ('absent-bootstrap', 'unchanged', 'install', 'remove'):
            calls = d / 'calls.jsonl'
            calls.write_text('')
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'vars': {'homelabinfra_infra': {'logs': LOGS} if case in ('unchanged', 'install') else {},
                              'homelabinfra_config': {'alloy_version': '1.22.1-1'},
                              'alloy_remove_unregistered': case == 'remove'},
                     'tasks': [{'ansible.builtin.include_tasks': str(d / 'tasks.yml')}]}]
            (d / 'play.yml').write_text(yaml.safe_dump(play))
            env = dict(os.environ, ANSIBLE_ACTION_PLUGINS=str(plugins), ALLOY_CALLS=str(calls),
                       ALLOY_CHANGED='1' if case == 'install' else '0')
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', str(d / 'play.yml')],
                                    env=env, text=True, capture_output=True, timeout=90)
            assert result.returncode == 0, (case, result.stdout, result.stderr)
            actions = [json.loads(line) for line in calls.read_text().splitlines()]
            if case == 'absent-bootstrap':
                assert actions == []
            elif case == 'remove':
                service = next(a['args'] for a in actions if a['module'] == 'systemd')
                assert service['state'] == 'stopped' and service['enabled'] is False
                assert any(a['module'] == 'apt' and a['args'].get('purge') for a in actions)
            else:
                service = next(a['args'] for a in actions if a['module'] == 'systemd')
                assert service['state'] == ('restarted' if case == 'install' else 'started')
                assert service['enabled'] is True
                if case == 'unchanged':
                    assert 'changed=0' in result.stdout
            print(f'PASS {case} task execution')

        plays = yaml.safe_load((ROOT / 'ansible/playbooks/maintenance/ship-logs.yml').read_text())
        plays[0]['tasks'] = [{'ansible.builtin.set_fact': {
            'homelabinfra_config': {'alloy_version': '1.22.1-1', 'ansible': {'ssh_user': 'root'}},
            'homelabinfra_infra': {'logs': LOGS}}}]
        plays[1]['become'] = False
        plays[1]['tasks'][0]['ansible.builtin.include_tasks'] = str(d / 'tasks.yml')
        (d / 'play.yml').write_text(yaml.safe_dump(plays))
        (d / 'inventory.yml').write_text(yaml.safe_dump({'all': {'children': {'lab_managed': {'hosts': {
            'guest-reachable': {'ansible_connection': 'local'},
            'guest-unreachable': {'ansible_connection': 'local'}}}}}}))
        calls.write_text('')
        env.update(ALLOY_CHANGED='0')
        result = subprocess.run([str(ANSIBLE), '-i', str(d / 'inventory.yml'), str(d / 'play.yml')],
                                env=env, text=True, capture_output=True, timeout=90)
        assert result.returncode != 0, result.stdout
        assert 'guest-unreachable' in result.stdout and 'unreachable=1' in result.stdout
        actions = [json.loads(line) for line in calls.read_text().splitlines()]
        assert any(a['module'] == 'systemd' and a['args']['state'] == 'started' for a in actions)
        assert 'guest-reachable' in result.stdout
        print('PASS Ship Logs finishes reachable guests and fails naming unreachable guests')
        assert plays[1]['hosts'] == 'lab_managed:!lab_app_rundeck'
        calls.write_text('')
        result = subprocess.run([str(ANSIBLE), '-i', str(d / 'inventory.yml'), str(d / 'play.yml'),
                                 '--limit', 'lab_managed'], env=env, text=True,
                                capture_output=True, timeout=90)
        assert result.returncode != 0
        assert 'Include localhost in --limit' in result.stdout
        assert calls.read_text() == ''
        print('PASS omitted localhost refuses collector mutation before loading registry')



if __name__ == '__main__':
    shared_repository()
    render_cases()
    fresh_docker_guests()
    convergence()
