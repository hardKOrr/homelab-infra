#!/usr/bin/env python3
"""Execute the real rollback transaction against fake node-local system commands."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import yaml

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'gate/repo_root.py').exists())
BASE = ROOT / 'ansible/tasks/proxmox/reconcile-host-firewall-baseline'
ANSIBLE = Path.home() / '.venvs/homelab-ansible/bin/ansible-playbook'
entry = yaml.safe_load(BASE.with_suffix('.yml').read_text())
transaction = next(t for t in entry if 'block' in t)
local = yaml.safe_load((BASE.parent / 'arm-host-firewall-local-rollback.yml').read_text())

for scenario in ('success', 'member-fail', 'cluster-fail', 'refresh-fail', 'bad-action', 'no-change', 'refresh-success'):
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        log = temp / 'calls'
        mock = temp / 'mock'
        mock.write_text('''#!/usr/bin/env python3
import json, sys
from pathlib import Path
node, scenario, log, *args = sys.argv[1:]
with open(log, 'a') as out: out.write(json.dumps([node, args]) + '\\n')
if args[1] == 'is-active':
    sys.exit(0 if node == 'pve-1' and scenario in ('refresh-fail', 'bad-action', 'refresh-success') else 3)
if args[1] == 'show':
    print('{ path=/usr/sbin/pve-firewall ; argv[]=/usr/sbin/pve-firewall start ; }' if scenario == 'bad-action' else '{ path=/usr/sbin/pve-firewall ; argv[]=/usr/sbin/pve-firewall stop ; }')
if args[0] == 'systemd-run':
    if (node == 'pve-2' and scenario in ('member-fail', 'refresh-fail')) or (scenario == 'cluster-fail' and '--on-active=10min' in args): sys.exit(1)
''')
        mock.chmod(0o755)
        def rewrite(tasks):
            tasks = copy.deepcopy(tasks)
            for task in tasks:
                for section in ('block', 'rescue'):
                    if section in task: task[section] = rewrite(task[section])
                if 'ansible.builtin.include_tasks' in task:
                    task['ansible.builtin.include_tasks'] = str(temp / 'local.yml')
                if 'ansible.builtin.command' in task:
                    node = task.pop('delegate_to', 'pve-1')
                    argv = task['ansible.builtin.command']['argv']
                    task['ansible.builtin.command']['argv'] = [str(mock), node, scenario, str(log)] + argv
            return tasks
        (temp / 'local.yml').write_text(yaml.safe_dump(rewrite(local)))
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'homelabinfra_no_log': False, 'homelabinfra_config': {'proxmox': {'node': 'pve-1'}},
            '_pve_fw_plan': {'members': ['pve-1', 'pve-2']},
            '_pve_fw_initial_plan': {'changed': scenario != 'no-change'},
            '_pve_fw_rollback_timer_status': {'rc': 3}, '_pve_fw_new_local_timers': [], '_pve_fw_new_cluster_timer': False,
        }, 'tasks': rewrite([transaction])}]
        (temp / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(temp / 'play.yml')],
                                capture_output=True, text=True, env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible/ansible.cfg')})
        assert (result.returncode == 0) == (scenario in ('success', 'no-change', 'refresh-success')), result.stdout[-4000:]
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        arms = [(node, args) for node, args in calls if args[0] == 'systemd-run']
        stops = [(node, args) for node, args in calls if args[1] == 'stop']
        if scenario == 'success':
            assert [node for node, _ in arms] == ['pve-1', 'pve-2', 'pve-1'], calls
            assert arms[-1][1][2] == '--on-active=10min', calls
            assert not stops, calls
        if scenario == 'refresh-success':
            assert [node for node, _ in arms] == ['pve-2', 'pve-1'], calls
            assert any(args[1] == 'restart' for _, args in calls), calls
            assert not stops, calls
        if scenario == 'no-change': assert not calls, calls
        if scenario in ('member-fail', 'refresh-fail', 'bad-action'):
            assert not any('--on-active=10min' in args for _, args in arms), calls
        if scenario == 'refresh-fail':
            assert not any(node == 'pve-1' and 'homelab-infra-fw-local-rollback.timer' in args for node, args in stops), calls
        if scenario in ('member-fail', 'cluster-fail'):
            assert sum('homelab-infra-fw-local-rollback.timer' in args for _, args in stops) == 2, calls
        if scenario == 'bad-action': assert not arms, calls
        print(scenario + ': PASS')
