#!/usr/bin/env python3
"""Run Forgejo's portable database backup and restore: the rendered jobs write the dump into the data archive and read it back, and the restore guard accepts or refuses archive paths.

The static assertions are in gate/proofs/forgejo/test-forgejo-kubernetes-config.py.

Guards against: a Forgejo database backup or restore job that loses the dump or accepts a bad restore.
"""
import os
import importlib.util
import subprocess
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
os.environ['ANSIBLE_CONFIG'] = str(ROOT / 'ansible/ansible.cfg')


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


def render(path, variables):
    return Templar(loader=DataLoader(), variables=variables).template((ROOT / path).read_text())


def walk(tasks):
    for task in tasks:
        yield task
        for key in ('block', 'rescue', 'always'):
            yield from walk(task.get(key, []))


def main():
    defaults = load('ansible/vars/app-defaults/forgejo.yml')['forgejo_defaults']
    recovery = load('ansible/roles/forgejo/tasks/recovery-inputs.yml')
    spec = importlib.util.spec_from_file_location('shared_recovery_tests', ROOT / 'gate/test-k8s-recovery-jobs.py')
    shared = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shared)
    real_db = shared.database_steps()['postgresql']
    portable_db = Templar(loader=DataLoader(), variables={
        'k8s_database_step': real_db, **recovery[1]['vars']
    }).template(recovery[1]['ansible.builtin.set_fact']['_forgejo_k8s_database'])
    pod, containers = shared.restore_pod('restore', [{'name': 'data', 'claim': 'forgejo-data', 'owner': '1000:1000'}], portable_db)
    scripts = '\n'.join(c['args'][0] for c in containers)
    assert '"${SNAPSHOT}" data.pxar /recovery/database' in scripts
    assert 'database.pxar /recovery/database' not in scripts
    load_container = next(c for c in containers if c['name'] == 'load')
    assert next(e['value'] for e in load_container['env'] if e['name'] == 'DUMP_DIR') == '/recovery/database/database'
    for container in containers:
        subprocess.run(['sh', '-n'], input=container['args'][0], text=True, check=True)
    _, cron = shared.backup_documents([{'name': 'data', 'claim': 'forgejo-data', 'dump_writable': True}], portable_db, stop=['forgejo'])
    dump_container = next(c for c in cron['spec']['jobTemplate']['spec']['template']['spec']['initContainers'] if c['name'] == 'dump')
    assert {'name': 'volume-data', 'mountPath': '/volumes/data'} in dump_container['volumeMounts']
    assert 'cp "${DUMP_DIR}/${DB_NAME}.dump" /volumes/data/database/forgejo.dump' in dump_container['args'][0]
    guard = next(t for t in load('ansible/tasks/kubernetes/recovery-restore.yml')
                 if t['name'] == 'k8s restore | Validate the database archive location')
    for archive, directory, accepted in [('data', 'database', True), ('database', '', True),
                                         ('data;id', 'database', False), ('data', '../database', False),
                                         ('data', '/database', False)]:
        context = {'k8s_recovery': {'database': {'archive': archive, 'archive_path': directory}}}
        checks = [Templar(loader=DataLoader(), variables=context).template('{{ ' + expr + ' }}')
                  for expr in guard['ansible.builtin.assert']['that']]
        assert all(checks) == accepted, (archive, directory)
    # The shared firewall upstream: the ingress VIP by default, an explicit upstream wins.
    firewall = load('ansible/tasks/kubernetes/open-app-access.yml')[0]['block'][-1]
    upstream = firewall['vars']['wiring_upstream_host']
    cluster = {'homelabinfra_infra': {'kubernetes': {'ingress_vip': '192.0.2.20'}}}
    assert Templar(loader=DataLoader(), variables=cluster).template(upstream) == '192.0.2.20'
    assert Templar(loader=DataLoader(), variables=cluster | {'k8s_firewall_upstream_host': '192.0.2.21'}).template(upstream) == '192.0.2.21'
    print('forgejo-kubernetes behavior checks passed')


if __name__ == '__main__':
    main()
