#!/usr/bin/env python3
"""Render Forgejo's workload and check its static inputs and dispatch.

gate/test-forgejo-kubernetes.py runs the behavior."""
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
    assert defaults['hosting']['method'] == 'docker'
    assert defaults['hosting']['supported'] == ['docker-vm', 'docker-lxc', 'kubernetes', 'native-lxc', 'native-vm']
    variables = {'instance': 'forgejo', 'forgejo_fqdn': 'forgejo.example.test',
                 'app_config': defaults, '_forgejo_k8s_env': {'USER_UID': '1000'}}
    env_vars = variables | {'ansible_managed': 'Ansible managed',
        'homelabinfra_infra': {'kubernetes': {'nodes': [{'ip_address': '192.0.2.21'}]}},
        'app_config': defaults | {'hosting': {'method': 'kubernetes'}, 'app': defaults['app'] | {
            'database_host': '192.0.2.30', 'database_port': 5432,
            'database_user': 'forgejo', 'database_password': 'fixture=value'}}}
    env_text = render('ansible/roles/forgejo/templates/forgejo.env.j2', env_vars)
    env = Templar(loader=DataLoader(), variables={'text': env_text}).template(
        "{{ dict(text.splitlines() | reject('match', '^#|^$') | map('split', '=', 1)) }}")
    assert env['FORGEJO__database__PASSWD'] == 'fixture=value'
    assert env['FORGEJO__server__SSH_DOMAIN'] == '192.0.2.21'
    assert env['FORGEJO__server__SSH_PORT'] == '30222'
    docs = list(yaml.safe_load_all(render('ansible/roles/forgejo/templates/manifest.yaml.j2', variables)))
    claim = next(d for d in docs if d['kind'] == 'PersistentVolumeClaim')
    assert claim['metadata']['name'] == 'forgejo-data'
    assert 'storageClassName' not in claim['spec']
    deployment = next(d for d in docs if d['kind'] == 'Deployment')
    assert deployment['spec']['strategy']['type'] == 'Recreate'
    pod = deployment['spec']['template']['spec']
    assert pod['automountServiceAccountToken'] is False
    assert 'runAsUser' not in pod.get('securityContext', {})  # official image starts s6 as root
    app = pod['containers'][0]
    assert app['volumeMounts'] == [{'name': 'data', 'mountPath': '/data', 'subPath': 'forgejo'}]
    assert app['envFrom'] == [{'secretRef': {'name': 'forgejo-env'}}]
    assert app['readinessProbe']['httpGet'] == {'path': '/api/healthz', 'port': 3000}
    seed = pod['initContainers'][0]['args'][0]
    assert 'if [ ! -e /archive/forgejo/gitea/conf/app.ini ]; then' in seed
    assert 'forgejo generate secret SECRET_KEY' in seed
    subprocess.run(['sh', '-n'], input=seed, text=True, check=True)
    ssh = next(d for d in docs if d['kind'] == 'Service' and d['metadata']['name'].endswith('-ssh'))
    assert ssh['spec']['ports'][0]['nodePort'] == 30222
    ingress = next(d for d in docs if d['kind'] == 'Ingress')
    assert ingress['spec']['rules'][0]['host'] == 'forgejo.example.test'
    assert ingress['spec']['rules'][0]['http']['paths'][0]['path'] == '/'
    hook = load('ansible/roles/forgejo/tasks/deploy-record.yml')
    endpoint = next(t for t in hook if t['name'] == 'Forgejo | Record the endpoint for app-to-app consumers')
    registration = Templar(loader=DataLoader(), variables=variables | endpoint['vars'] | {
        'app_config': defaults | {'hosting': {'method': 'kubernetes'}},
        '_deploy_fqdn': 'forgejo.example.test',
    }).template(endpoint['vars']['generated_facts_data'])
    assert registration['forgejo']['url'] == 'https://forgejo.example.test/'
    recovery = load('ansible/roles/forgejo/tasks/recovery-inputs.yml')
    assert recovery[0]['vars']['k8s_database_step_source'] == 'registered'
    db = {'dump': 'shared-dump', 'load': 'shared-load', 'image': 'postgres:17'}
    resolved = Templar(loader=DataLoader(), variables={'k8s_database_step': db} | recovery[1]['vars']).template(
        recovery[1]['ansible.builtin.set_fact']['_forgejo_k8s_database'])
    assert resolved['archive'] == 'data' and resolved['archive_path'] == 'database'
    assert resolved['dump'].startswith('shared-dump\n')
    assert '/volumes/data/database/forgejo.dump' in resolved['dump']
    assert resolved['load'].rstrip().endswith('shared-load')
    assert '${DUMP_DIR}/../forgejo/gitea/conf/app.ini' in resolved['load']
    kube_tasks = load('ansible/roles/forgejo/tasks/kubernetes.yml')
    backup = next(t for t in kube_tasks if t.get('ansible.builtin.include_tasks', '').endswith('recovery-backup.yml'))
    assert backup['vars']['k8s_recovery']['archives'] == [
        {'name': 'data', 'claim': '{{ instance }}-data', 'dump_writable': True}]
    access = next(t for t in kube_tasks if t.get('ansible.builtin.include_tasks', '').endswith('open-app-access.yml'))
    assert access['vars']['firewall_inbound_ports'] == {'forgejo-ssh': '{{ app_config.app.ssh_node_port }}'}
    firewall = load('ansible/tasks/kubernetes/open-app-access.yml')[0]['block'][-1]
    upstream = firewall['vars']['wiring_upstream_host']
    cluster = {'homelabinfra_infra': {'kubernetes': {'ingress_vip': '192.0.2.20'}}}
    assert Templar(loader=DataLoader(), variables=cluster).template(upstream) == '192.0.2.20'
    assert Templar(loader=DataLoader(), variables=cluster | {'k8s_firewall_upstream_host': '192.0.2.21'}).template(upstream) == '192.0.2.21'
    assert any(t.get('ansible.builtin.include_tasks', '').endswith('claim-node-port.yml') for t in kube_tasks)
    restore = load('ansible/roles/forgejo/tasks/restore-kubernetes.yml')[-1]
    assert restore['ansible.builtin.include_tasks'].endswith('kubernetes/recovery-restore.yml')
    assert restore['vars']['k8s_recovery']['archives'][0]['owner'] == '1000:1000'
    dispatcher = load('ansible/roles/forgejo/tasks/main.yml')
    assert dispatcher[0]['when'] == "app_config.hosting.method | default('docker') == 'kubernetes'"
    assert dispatcher[1]['when'] == "app_config.hosting.method | default('docker') == 'docker'"
    assert dispatcher[1]['ansible.builtin.include_tasks'] == 'docker.yml'
    print('Forgejo Kubernetes workload and portable recovery checks passed')


if __name__ == '__main__':
    main()
