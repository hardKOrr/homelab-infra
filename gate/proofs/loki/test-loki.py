#!/usr/bin/env python3
"""Exercise Loki templates, scoped access, recovery inputs and Grafana API convergence."""
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')
ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'


def read(path):
    return yaml.safe_load((ROOT / path).read_text())


def render(value, variables):
    return Templar(loader=DataLoader(), variables=variables).template(value)


def contracts():
    defaults = read('ansible/vars/app-defaults/loki.yml')['loki_defaults']
    app = render(defaults, {'instance': 'loki'})
    variables = {'app_config': app, 'instance': 'loki'}
    assert app['hosting']['supported'] == ['docker-lxc', 'docker-vm']
    role = ROOT / 'ansible/roles/loki'
    config = yaml.safe_load(render((role / 'templates/loki.yml.j2').read_text(), variables))
    assert config['auth_enabled'] is False
    assert config['limits_config']['retention_period'] == '336h'
    assert config['compactor']['retention_enabled'] is True
    assert config['compactor']['delete_request_store'] == 'filesystem'
    assert config['schema_config']['configs'][0]['index']['period'] == '24h'
    assert config['schema_config']['configs'][0]['object_store'] == 'filesystem'
    assert config['ingester']['wal']['dir'].startswith('/loki/')
    assert config['ingester']['wal']['flush_on_shutdown'] is True
    changed = copy.deepcopy(app)
    changed['app']['retention_days'] = 2
    rendered = render((role / 'templates/loki.yml.j2').read_text(), {'app_config': changed})
    assert yaml.safe_load(rendered)['limits_config']['retention_period'] == '48h'
    compose = yaml.safe_load(render((role / 'templates/docker-compose.yml.j2').read_text(), variables))
    service = compose['services']['loki']
    assert '-target=all' in service['command']
    assert '/opt/loki/data:/loki' in service['volumes']
    assert service['ports'] == ['3100:3100']
    assert service['user'] == '10001:10001'
    guards = read('ansible/roles/loki/tasks/main.yml')[0]['ansible.builtin.assert']['that']
    for value, expected in [(14, True), (1, True), (0, False), (-1, False), (1.5, False), ('oops', False)]:
        trial = copy.deepcopy(app)
        trial['app']['retention_days'] = value
        assert all(render('{{ ' + g + ' }}', {'app_config': trial}) for g in guards) == expected
    verify = read('ansible/roles/loki/tasks/verify.yml')[-1]['ansible.builtin.assert']['that']
    for data, expected in [(None, True), ([], True), (['service_name'], True),
                           ('frontend', False), ({'bad': 'response'}, False), (3, False)]:
        assert all(render('{{ ' + g + ' }}', {'_loki_labels': {'json':
            {'status': 'success', 'data': data}}}) for g in verify) == expected
    prep_tasks = read('ansible/roles/loki/tasks/deploy-prepare.yml')
    networks_guard = prep_tasks[0]['ansible.builtin.assert']['that'][0]
    assert not render('{{ ' + networks_guard + ' }}', {'homelabinfra_config': {}})
    prepare = prep_tasks[-1]
    variables['homelabinfra_config'] = {'networks': {
        'apps': {'gateway': '192.0.2.1'}, 'nodes': {'gateway': '198.51.100.1'}}}
    variables['_loki_networks'] = variables['homelabinfra_config']['networks']
    rules = render(prepare['ansible.builtin.set_fact']['firewall_extra_egress'], variables)
    assert {r['interface_host'] for r in rules} == {'192.0.2.1', '198.51.100.1'}
    assert all(r['to_guest'] and r['port'] == '3100' for r in rules)
    access = read('ansible/tasks/firewall/open-app-access.yml')[0]
    resolved = render(access['ansible.builtin.set_fact']['_fw_egress'], access['vars'] | {
        'app_config': app, 'wiring_firewall': {}, 'firewall_extra_egress': rules,
        'homelabinfra_infra': {'firewall': {'base': {'enabled': True, 'rules': [
            {'action': 'block', 'sequence': 500}]}}}})
    assert all(r['sequence'] == 499 and 'sequence_before_base' not in r for r in resolved)
    assert len(resolved) == len(rules)
    # Shared firewall converts each source interface to its CIDR and guest-only target.
    firewall = read('ansible/tasks/wiring/firewall-opnsense.yml')[0]
    build = next(t for t in firewall['block'] if t['name'].endswith('Build the declared rules'))
    desired = json.loads(render(build['vars']['_fw_filter_json'], {
        '_fw_egress_entries_json': json.dumps([
            {'rule': r, 'matches': [{'cidr': cidr, 'interface': name}]}
            for r, cidr, name in zip(rules, ['192.0.2.0/24', '198.51.100.0/24'], ['opt1', 'opt2'])]),
        '_fw_source_net': '192.0.2.20', '_fw_interfaces': ['opt1'], '_fw_cfg': {},
        'wiring_upstream_host': '192.0.2.20', 'fw_owner_prefix': 'homelab-infra: loki '}))
    assert {r['fields']['source_net'] for r in desired} == {'192.0.2.0/24', '198.51.100.0/24'}
    assert all(r['fields']['destination_net'] == '192.0.2.20' for r in desired)
    deploy = read('ansible/playbooks/apps/deploy.yml')
    monitor = next(t for p in deploy for t in p.get('tasks', [])
                   if t['name'] == 'Monitor an unrouted service')
    variables.update(wiring_upstream_host='192.0.2.20', wiring_upstream_scheme='http',
                     wiring_upstream_port=3100, _deploy_routed=False,
                     homelabinfra_infra={'monitoring': {'provider': 'uptime_kuma'}})
    assert all(render('{{ ' + g + ' }}', variables) for g in monitor['when'])
    assert render(monitor['vars']['wiring_monitor_url'], variables) == 'http://192.0.2.20:3100/ready'
    assert app['routing']['proxy'] == 'none' and app['routing']['identity'] == 'none'
    wiring = read('ansible/playbooks/maintenance/check-wiring.yml')
    decision = next(t for p in wiring for t in p.get('tasks', [])
                    if t.get('name') == 'Decide what Deploy wires')
    assert render(decision['ansible.builtin.set_fact']['_cw_wired'], {
        'app_config': app, '_cw_routing': app['routing']}) == ['monitor']
    backup = read('ansible/roles/loki/tasks/backup.yml')
    archive = next(t['vars'] for t in backup if 'pbs_client_archives' in t.get('vars', {}))
    restore = read('ansible/roles/loki/tasks/restore.yml')[-1]['vars']
    assert archive['pbs_client_stop_services'] == ['{{ app_config.app.service_name }}']
    assert archive['pbs_client_archives'] == [{'name': 'data.pxar', 'path': '{{ app_config.app.data_path }}'}]
    assert restore['recovery_swap_archives'] == ['data.pxar']
    assert restore['recovery_swap_paths'][0]['owner'] == 10001
    spec = importlib.util.spec_from_file_location('registry_forget', ROOT / 'ansible/scripts/registry-forget.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    registry = {'logs': {'provider': 'loki', 'instance': 'loki'}, 'metrics': {'instance': 'observability'}}
    assert module.prune(registry, 'loki') == {'metrics': {'instance': 'observability'}}
    record = read('ansible/roles/loki/tasks/deploy-record.yml')[0]
    variables['recovery_isolated'] = True
    assert not render('{{ ' + record['when'] + ' }}', variables)
    variables['recovery_isolated'] = False
    entry = render(record['vars']['generated_facts_data'], variables)
    assert entry == {'provider': 'loki', 'instance': 'loki', 'host': 'http://192.0.2.20:3100',
                     'push_url': 'http://192.0.2.20:3100/loki/api/v1/push'}


class Grafana(BaseHTTPRequestHandler):
    sources = []
    writes = []

    def log_message(self, *args):
        pass

    def reply(self, code, data):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        assert self.path == '/api/datasources', self.path
        self.reply(200, self.sources)

    def do_POST(self):
        assert self.path == '/api/datasources'
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert not any(s['name'] == body['name'] for s in self.sources)
        self.sources.append(body)
        self.writes.append(('create', body['name']))
        self.reply(200, {'datasource': body})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        source = next(s for s in self.sources if self.path.endswith('/' + s['uid']))
        source.update(body)
        self.writes.append(('update', body['name']))
        self.reply(200, {'datasource': body})

    def do_DELETE(self):
        source = next(s for s in self.sources if self.path.endswith('/' + s['uid']))
        self.sources.remove(source)
        self.writes.append(('delete', source['name']))
        self.reply(200, {'message': 'Data source deleted'})


def api_lifecycle():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Grafana)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            infra = {'metrics': {'provider': 'prometheus_grafana', 'host': f'http://127.0.0.1:{server.server_port}',
                                 'admin_user': 'fixture', 'admin_password': os.urandom(12).hex()},
                     'logs': {'provider': 'loki', 'instance': 'loki', 'host': 'http://192.0.2.20:3100'}}
            variables = {'homelabinfra_infra': infra, 'instance': 'loki', 'wiring_upstream_host': '192.0.2.20',
                         'app_config': {'app': {'port': 3100}}, 'observability_platform': True}
            def run(tasks, success=True, overrides=None):
                play = directory / 'play.yml'
                play.write_text(yaml.safe_dump([dict(hosts='localhost', gather_facts=False,
                    vars=variables | (overrides or {}), tasks=tasks)]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                                        capture_output=True, text=True)
                assert (result.returncode == 0) == success, result.stdout + result.stderr
                return result.stdout
            def hook(path):
                tasks = read(path)
                for task in tasks:
                    if 'ansible.builtin.include_tasks' in task:
                        task['ansible.builtin.include_tasks'] = str(
                            (ROOT / path).parent.joinpath(task['ansible.builtin.include_tasks']).resolve())
                return tasks
            loki = hook('ansible/roles/loki/tasks/deploy-wire.yml')
            obs = hook('ansible/roles/observability/tasks/deploy-wire.yml')[-1:]
            remove = hook('ansible/roles/loki/tasks/remove-unwire.yml')
            # Both deployment orders converge on one source with exactly one write.
            for first, second in [(loki, obs), (obs, loki)]:
                Grafana.sources.clear()
                Grafana.writes.clear()
                run(first)
                run(second)
                run(first)
                assert Grafana.writes == [('create', 'loki')]
                assert len(Grafana.sources) == 1
                assert Grafana.sources[0]['url'] == infra['logs']['host']
            Grafana.sources[0]['url'] = 'http://192.0.2.99:3100'
            run(loki)
            assert Grafana.writes[-1] == ('update', 'loki')
            Grafana.sources.append(dict(uid='other', name='other', type='loki', access='proxy', url='http://other'))
            run(remove)
            writes = list(Grafana.writes)
            run(remove)
            assert Grafana.writes == writes
            assert [s['name'] for s in Grafana.sources] == ['other']
            run(loki, overrides={'homelabinfra_infra': {}})
            assert Grafana.writes == writes
            Grafana.sources.append(dict(uid='foreign', name='loki', type='prometheus', url='http://foreign'))
            run(loki, success=False)
            assert Grafana.writes == writes
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class LokiCanary(Grafana):
    records = []

    def do_POST(self):
        assert self.path == '/loki/api/v1/push'
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert len(body['streams']) == 1
        self.records[:] = body['streams']
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        request = urlparse(self.path)
        assert request.path == '/loki/api/v1/query_range'
        query = parse_qs(request.query)
        assert query['query'] == ['{homelabinfra_drill="p2-canary-loki-fixture"}']
        self.reply(200, {'status': 'success', 'data': {'result': self.records}})


def canary_lifecycle():
    server = ThreadingHTTPServer(('127.0.0.1', 0), LokiCanary)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            base = f'http://127.0.0.1:{server.server_port}'
            def run(action, success=True):
                variables = dict(instance='loki', drill_canary_action=action,
                                 drill_canary_id='fixture', drill_canary_epoch=1800000000,
                                 homelabinfra_infra={'logs': dict(provider='loki', instance='loki',
                                     host=base, push_url=base + '/loki/api/v1/push')})
                tasks = read('ansible/roles/loki/tasks/drill-canary.yml')
                # No need to wait for indexing in a synchronous API fixture.
                for task in tasks:
                    if 'retries' in task:
                        task['retries'] = 0
                play = Path(tmp) / 'play.yml'
                play.write_text(yaml.safe_dump([dict(hosts='localhost', gather_facts=False,
                                                    vars=variables, tasks=tasks)]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                                        capture_output=True, text=True)
                assert (result.returncode == 0) == success, result.stdout + result.stderr
            LokiCanary.records.clear()
            run('fresh')
            run('create')
            saved = copy.deepcopy(LokiCanary.records)
            run('verify')
            run('fresh', success=False)
            LokiCanary.records.clear()
            run('fresh')
            run('verify', success=False)
            LokiCanary.records[:] = saved
            run('verify')
            LokiCanary.records[0]['values'][1][1] = 'wrong recovery point'
            run('verify', success=False)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def docker_config():
    """Ask the shipped Loki binary to validate the rendered configuration."""
    app = render(read('ansible/vars/app-defaults/loki.yml')['loki_defaults'], {'instance': 'loki'})
    template = (ROOT / 'ansible/roles/loki/templates/loki.yml.j2').read_text()
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / 'loki.yml'
        config.write_text(render(template, {'app_config': app}))
        config.chmod(0o644)
        Path(tmp).chmod(0o755)
        subprocess.run(['docker', 'run', '--rm', '--network', 'none',
                        '--label', 'ao.session=' + os.environ['AO_SESSION_ID'],
                        '-v', f'{config}:/etc/loki/config.yml:ro', app['app']['image'],
                        '-config.file=/etc/loki/config.yml', '-verify-config=true'], check=True)
    print('Loki shipped image: rendered configuration accepted')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker', action='store_true', help='Validate config with the pinned Loki image')
    args = parser.parse_args()
    contracts()
    api_lifecycle()
    canary_lifecycle()
    if args.docker:
        docker_config()
    print('Loki: runtime, retention, scoped firewall, recovery and both Grafana deployment orders passed')
