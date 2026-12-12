#!/usr/bin/env python3
"""Render Mosquitto's contract; --docker also proves the shipped broker rejects anonymous MQTT."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import yaml
from jinja2 import Environment, StrictUndefined

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT


def read(path):
    return yaml.safe_load((ROOT / path).read_text())


def render_monitor_type(monitor, kind):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar
    return Templar(loader=DataLoader(), variables={
        'app_config': {'routing': {'monitor_type': kind}}
    }).template(monitor['vars']['wiring_monitor_type'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker', action='store_true', help='Run an isolated broker using Docker')
    args = parser.parse_args()
    defaults = read('ansible/vars/app-defaults/mosquitto.yml')['mosquitto_defaults']
    assert defaults['hosting']['supported'] == ['docker-lxc', 'docker-vm']
    assert defaults['routing'] == {'proxy': 'none', 'identity': 'none', 'monitor_type': 'port'}
    env = Environment(undefined=StrictUndefined)
    role = ROOT / 'ansible/roles/mosquitto'
    config = env.from_string((role / 'templates/mosquitto.conf.j2').read_text()).render()
    assert 'allow_anonymous false' in config
    assert 'persistence true' in config
    tasks = read('ansible/roles/mosquitto/tasks/main.yml')
    passwd = next(f for f in tasks[0]['vars']['compose_files'] if f['src'] == 'passwd.j2')
    assert passwd['force'] is False
    backup = read('ansible/roles/mosquitto/tasks/backup.yml')
    archive = next(t['vars'] for t in backup if 'pbs_client_archives' in t.get('vars', {}))
    assert archive['pbs_client_stop_services'] == ['{{ app_config.app.service_name }}']
    restore = read('ansible/roles/mosquitto/tasks/restore.yml')[-1]['vars']
    assert restore['recovery_swap_archives'] == [a['name'] for a in archive['pbs_client_archives']]
    assert restore['recovery_swap_paths'][0]['owner'] == 1883
    # Evaluate the shared Deploy opt-in for routed, unrouted and disabled providers.
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar
    deploy = read('ansible/playbooks/apps/deploy.yml')
    monitor = next(t for play in deploy for t in play.get('tasks', [])
                   if t.get('name') == 'Monitor an unrouted service')
    for routed, kind, provider, expected in [
        (False, 'port', 'uptime-kuma', True), (True, 'port', 'uptime-kuma', False),
        (False, '', 'uptime-kuma', False), (False, 'port', 'none', False),
    ]:
        templar = Templar(loader=DataLoader(), variables={
            '_deploy_routed': routed, 'app_config': {'routing': {'monitor_type': kind}},
            'homelabinfra_infra': {'monitoring': {'provider': provider}}})
        assert all(templar.template('{{ ' + guard + ' }}') for guard in monitor['when']) == expected
    assert render_monitor_type(monitor, 'port') == 'port'
    wiring = read('ansible/playbooks/maintenance/check-wiring.yml')
    decide = next(t for play in wiring for t in play['tasks']
                  if t.get('name') == 'Decide what Deploy wires')
    for routing, declared, expected in [
        ({'proxy': 'none', 'monitor_type': 'port'}, {}, ['monitor']),
        ({'proxy': 'none'}, {}, []),
        ({'proxy': 'internal'}, {}, ['route', 'dns', 'monitor', 'sso']),
        ({'proxy': 'none', 'monitor_type': 'port'}, {'wiring': ['dns']}, ['dns']),
    ]:
        templar = Templar(loader=DataLoader(), variables={
            'app_config': {'drill': declared}, '_cw_routing': routing})
        assert templar.template(decide['ansible.builtin.set_fact']['_cw_wired']) == expected
    with tempfile.TemporaryDirectory() as tmp:
        variables = {'instance': 'mqtt-proof', 'app_config': {'app': {
            **defaults['app'], 'port': 2883, 'data_path': tmp + '/data'}}}
        compose = yaml.safe_load(env.from_string((role / 'templates/docker-compose.yml.j2').read_text()).render(**variables))
        service = compose['services']['mosquitto']
        assert service['ports'] == ['2883:1883']
        assert service['user'] == '1883:1883'
        assert service['volumes'][1] == tmp + '/data:/mosquitto/data'
        if args.docker:
            name = 'mosquitto-proof-' + uuid.uuid4().hex[:10]
            def docker(*argv, check=True):
                return subprocess.run(['docker', *argv], text=True, capture_output=True, check=check)
            Path(tmp).chmod(0o755)
            conf = Path(tmp) / 'mosquitto.conf'
            conf.write_text(config)
            conf.chmod(0o644)
            docker('volume', 'create', '--label', 'ao.session=' + os.environ['AO_SESSION_ID'], name)
            try:
                docker('run', '--rm', '--label', 'ao.session=' + os.environ['AO_SESSION_ID'],
                       '-v', name + ':/mosquitto/data', '--entrypoint', 'sh', service['image'],
                       '-c', 'touch /mosquitto/data/passwd; chmod 600 /mosquitto/data/passwd; chown -R 1883:1883 /mosquitto/data')
                docker('run', '-d', '--name', name, '--label', 'ao.session=' + os.environ['AO_SESSION_ID'],
                       '-u', '1883:1883', '-v', str(conf) + ':/mosquitto/config/mosquitto.conf:ro',
                       '-v', name + ':/mosquitto/data', service['image'])
                # The exec client starts after Docker has started the broker; retry via
                # a bounded client shell inside the container rather than host polling.
                result = docker('exec', name, 'sh', '-c',
                    'for n in 1 2 3 4 5; do mosquitto_pub -h 127.0.0.1 -t proof -m denied; '
                    'r=$?; [ "$r" = 5 ] && exit 0; done; exit 1', check=False)
                assert result.returncode == 0, result.stderr
                script = (role / 'files/drill-canary.sh').read_text()
                def canary(action, final='false', check=True):
                    return subprocess.run(['docker', 'exec', '-i', name, 'sh', '-s', '--',
                                           action, 'proof-recovery', final], input=script,
                                          text=True, capture_output=True, check=check)
                canary('fresh')
                canary('create')
                docker('restart', name)
                canary('verify')
                canary('verify', 'true')
                canary('fresh')
                assert canary('verify', check=False).returncode != 0
            finally:
                docker('rm', '-f', name, check=False)
                docker('volume', 'rm', name, check=False)
    print('Mosquitto: render, preserved password seed, recovery inputs PASS' +
          ('; real broker anonymous refusal and recovery canaries PASS' if args.docker else ''))


if __name__ == '__main__':
    main()
