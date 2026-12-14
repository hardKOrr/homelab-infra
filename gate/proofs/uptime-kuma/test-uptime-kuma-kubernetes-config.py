#!/usr/bin/env python3
"""Guard Uptime Kuma's opt-in Kubernetes workload and cross-method recovery (static)."""

from pathlib import Path
import os

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
from k8s_workload import render_workload  # noqa: E402
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
init_plugin_loader()


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def render(source, variables):
    return Templar(loader=DataLoader(), variables=variables).template(source)


def task_named(tasks, name):
    return next(task for task in tasks if task.get("name") == name)


defaults = yaml.safe_load(read("ansible/vars/app-defaults/uptime-kuma.yml"))["uptime_kuma_defaults"]
assert defaults["hosting"] == {
    "method": "docker", "supported": ["docker-vm", "docker-lxc", "kubernetes", "native-lxc", "native-vm"], "impossible": {}
}
assert defaults["app"]["storage"] > 0
assert defaults["backup"]["client"]["image"] == "buildpack-deps:bookworm-curl"
assert {rule["port"] for rule in defaults["firewall"]["egress"]} == {80, 443}

# A shim on playbooks/apps/deploy.yml; gate/app-matrix.yml records what each method reaches.
assert yaml.safe_load(read("ansible/playbooks/apps/uptime-kuma.yml")) == [{
    "name": "Deploy uptime-kuma",
    "ansible.builtin.import_playbook": "deploy.yml",
    "vars": {"app": "uptime-kuma"},
}]
assert "configure.yml" in read("ansible/roles/uptime-kuma/tasks/main.yml")
# Kubernetes sets Kuma up through its route, so after the wiring: the deploy-wire hook
# configures it, records the monitoring key and then registers Kuma's own monitor.
wire = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/deploy-wire.yml"))[0]
assert wire["when"] == "app_config.hosting.method == 'kubernetes'"
assert [t.get("ansible.builtin.include_tasks") for t in wire["block"]] == [
    "configure-kubernetes.yml", "record-facts.yml", "../../../tasks/providers/monitoring/uptime_kuma/wire.yml",
]
record = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/deploy-record.yml"))[0]
assert "app_config.hosting.method in ['docker', 'native']" in record["when"]
# Monitoring is one lab-wide key: only the platform Kuma records it, on every method.
# The instance monitoring.next names records monitoring.next; any other instance records nothing.
import jinja2
_env = jinja2.Environment()
_env.filters["bool"] = lambda v: str(v).lower() == "true"
def _records(when, platform, nxt):
    return _env.from_string("{{ " + when + " }}").render(uptime_kuma_platform=platform, uptime_kuma_next=nxt) == "True"
_hook_when = wire["block"][1]["when"]
assert "uptime_kuma_platform | bool or uptime_kuma_next | bool" in record["when"]
assert _hook_when == "uptime_kuma_platform | bool or uptime_kuma_next | bool"
for platform, nxt, expected in [(True, False, True), (False, True, True), (False, False, False)]:
    assert _records(_hook_when, platform, nxt) == expected, (platform, nxt)
# ...and only it keeps its account in the shared item; another Kuma uses its own.
assert "homelab-infra/monitoring" not in read("ansible/roles/uptime-kuma/tasks/configure.yml")
assert "homelabinfra_infra.monitoring" not in read("ansible/roles/uptime-kuma/tasks/configure.yml")

manifest = render_workload("uptime-kuma", {
    "instance": "uptime-kuma",
    "uptime_kuma_fqdn": "uptime-kuma.example.test",
    "homelabinfra_config": {"timezone": "UTC"},
    "app_config": defaults,
})
objects = {doc["kind"]: doc for doc in manifest}
assert {"PersistentVolumeClaim", "Deployment", "Service", "Ingress"} <= objects.keys()

pvc = objects["PersistentVolumeClaim"]
assert pvc["metadata"]["name"] == "uptime-kuma-storage"
assert "storageClassName" not in pvc["spec"]
assert pvc["spec"]["resources"]["requests"]["storage"] == "5Gi"

deployment = objects["Deployment"]
assert deployment["spec"]["strategy"]["type"] == "Recreate"
container = deployment["spec"]["template"]["spec"]["containers"][0]
assert container["image"] == f"louislam/uptime-kuma:{defaults['app']['image_tag']}"
assert container["volumeMounts"] == [{"name": "storage", "mountPath": "/app/data"}]
assert container["startupProbe"]["httpGet"] == {"path": "/api/entry-page", "port": 3001}

service = objects["Service"]
assert service["spec"]["ports"] == [{"port": 3001, "targetPort": 3001}]
assert objects["Ingress"]["spec"]["rules"][0]["host"] == "uptime-kuma.example.test"

k8s_tasks = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/kubernetes.yml"))
# Deploy opens the declared egress; the role does not include the shared file again.
assert "open-app-access" not in str(k8s_tasks)
backup = task_named(k8s_tasks, "Uptime Kuma Kubernetes | Schedule the shared application recovery")
assert backup["ansible.builtin.include_tasks"].endswith(
    "tasks/kubernetes/recovery-backup.yml"
)
assert backup["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ instance }}-storage"}
]
assert backup["vars"]["k8s_recovery"]["stop"] == ["{{ instance }}"]

restore_dispatch = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/restore.yml"))
assert any(task.get("ansible.builtin.include_tasks") == "restore-kubernetes.yml"
           for task in restore_dispatch)
assert any(task.get("ansible.builtin.include_tasks") == "restore-guest.yml"
           for task in restore_dispatch)
restore = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/restore-kubernetes.yml"))
shared_restore = task_named(restore, "Uptime Kuma Kubernetes restore | Use the shared recovery Job")
assert shared_restore["ansible.builtin.include_tasks"].endswith(
    "tasks/kubernetes/recovery-restore.yml"
)
assert shared_restore["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ restore_target }}-storage"}
]
assert shared_restore["vars"]["k8s_recovery"]["stop"] == ["{{ restore_target }}"]

# Docker PBS points and Kubernetes recovery Jobs both carry the whole data directory as
# data.pxar, so a method switch does not translate or omit the live monitor database.
docker_backup = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/backup.yml"))
docker_upload = task_named(
    docker_backup,
    "Uptime Kuma backup | Quiesce Uptime Kuma and archive its data directory to PBS",
)
docker_restore = yaml.safe_load(read("ansible/roles/uptime-kuma/tasks/restore-guest.yml"))
assert docker_upload["vars"]["pbs_client_archives"] == [
    {"name": "data.pxar", "path": "{{ _kuma_backup_data_path }}"}
]
assert "data.pxar" in str(docker_restore)

common = read("ansible/roles/uptime-kuma/tasks/configure.yml")
k8s_configure = read("ansible/roles/uptime-kuma/tasks/configure-kubernetes.yml")
assert "configure.yml" in k8s_configure
assert "host: \"{{ _kuma_registry_url }}\"" in common
assert "kuma_url: \"{{ _kuma_registry_url }}\"" in common

k8s_config_tasks = yaml.safe_load(k8s_configure)
route_wait = task_named(k8s_config_tasks, "Uptime Kuma Kubernetes | Wait for its published route")
assert route_wait["failed_when"] is False
assert route_wait["retries"] == 30
route_degradation = task_named(
    k8s_config_tasks, "Uptime Kuma Kubernetes | Record an unavailable published route"
)
assert route_degradation["ansible.builtin.include_tasks"].endswith(
    "tasks/report-degradation.yml"
)
assert route_degradation["vars"]["degradation_fatal"] is False
assert "_kuma_k8s_route_reachable" in route_degradation["when"]
configure_route = task_named(
    k8s_config_tasks,
    "Uptime Kuma Kubernetes | Configure the application through the shared role tasks",
)
assert configure_route["when"] == "_kuma_k8s_route_reachable | bool"
registry_facts = task_named(
    k8s_config_tasks,
    "Uptime Kuma Kubernetes | Preserve registry facts while its route is unavailable",
)
assert "kuma_url" in registry_facts["ansible.builtin.set_fact"]
assert "kuma_admin_username" in registry_facts["ansible.builtin.set_fact"]
# An unanswered route is a reported gap, which fails the Deploy before its notice.
self_monitor = wire["block"][2]
assert any("_kuma_k8s_route_reachable" in condition for condition in self_monitor["when"])

print("Uptime Kuma: opt-in Kubernetes deploy, shared setup and cross-method recovery passed")
