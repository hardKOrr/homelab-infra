#!/usr/bin/env python3
"""Check Redis's Kubernetes workload and static recovery inputs.

gate/test-redis-kubernetes.py runs the behavior."""

from pathlib import Path
import subprocess

from jinja2 import Environment, StrictUndefined
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/redis"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))


defaults = load("ansible/vars/app-defaults/redis.yml")["redis_defaults"]
assert defaults["hosting"]["method"] == "native"
assert defaults["app"]["storage"] > 0 and defaults["app"]["port"] == 6379
assert defaults["backup"]["client"]["image"] and defaults["backup"]["schedule"]
assert defaults["routing"] == {"proxy": "none", "identity": "none"}

# The Deploy path (shim, hooks, consumer access, registry) is in
# gate/proofs/database-backend/test-database-backend-deploy.py.

# ── Manifest ────────────────────────────────────────────────────────────────────────────
context = {
    "instance": "redis-test",
    "_redis_maxmemory_mib": 256,
    "_redis_maxmemory_policy": "noeviction",
    "_redis_config_checksum": "abc",
    "homelabinfra_config": {"timezone": "UTC"},
    "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.10"}},
    "app_config": {"app": {"image": "redis:7", "port": 6380, "storage": 2}},
}
environment = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
template = environment.from_string((ROLE / "templates/manifest.yaml.j2").read_text(encoding="utf-8"))
objects = {
    item["kind"]: item for item in yaml.safe_load_all(template.render(**context)) if item
}
assert {"ConfigMap", "PersistentVolumeClaim", "Deployment", "Service"} == set(objects)
# Shared restore recreates the ConfigMap with these ownership labels; Deploy must
# accept that shape without a corrective apply after recovery.
assert objects["ConfigMap"]["metadata"]["labels"] == {
    "app.kubernetes.io/instance": "redis-test",
    "app.kubernetes.io/managed-by": "homelab-infra",
}
conf = objects["ConfigMap"]["data"]["redis.conf"]
assert "aclfile /data/users.acl" in conf and "maxmemory 256mb" in conf and "protected-mode yes" in conf
pvc = objects["PersistentVolumeClaim"]["spec"]
assert "storageClassName" not in pvc and pvc["resources"]["requests"]["storage"] == "2Gi"
deployment = objects["Deployment"]["spec"]
assert deployment["strategy"]["type"] == "Recreate" and deployment["replicas"] == 1
pod = deployment["template"]["spec"]
container = pod["containers"][0]
assert container["image"] == "redis:7" and container["args"] == ["/etc/homelab-infra/redis.conf"]
assert container["ports"] == [{"containerPort": 6379}]
env = {e["name"]: e for e in pod["initContainers"][0]["env"]}
assert env["PASSWORD_SHA256"]["valueFrom"]["secretKeyRef"] == {"name": "redis-test", "key": "password-sha256"}
# The password itself never reaches a manifest or the process list.
assert "requirepass" not in conf and "PASSWORD" not in {e["name"] for e in container["env"]}
service = objects["Service"]
selector = service["spec"]["selector"]
pod_labels = deployment["template"]["metadata"]["labels"]
assert all(pod_labels.get(key) == value for key, value in selector.items())
for component in ("backup", "restore"):
    recovery_labels = dict(pod_labels, **{"app.kubernetes.io/component": component})
    assert not all(recovery_labels.get(key) == value for key, value in selector.items())
vip = context["homelabinfra_infra"]["kubernetes"]["ingress_vip"]
assert service["spec"]["type"] == "LoadBalancer"
assert service["spec"]["ports"][0]["port"] == 6380 and service["spec"]["ports"][0]["targetPort"] == 6379
assert service["metadata"]["annotations"]["metallb.io/loadBalancerIPs"] == vip
assert service["metadata"]["annotations"]["metallb.io/allow-shared-ip"] == vip
assert "Ingress" not in objects

# ── Deploy tasks ────────────────────────────────────────────────────────────────────────
deploy = load("ansible/roles/redis/tasks/kubernetes.yml")
names = [t["name"] for t in deploy]
assert names.index("Redis Kubernetes | Store the backend password") < names.index(
    "Redis Kubernetes | Apply the workload manifest"
)
backup = next(
    t for t in deploy if str(t.get("ansible.builtin.include_tasks", "")).endswith("recovery-backup.yml")
)
recovery = backup["vars"]["k8s_recovery"]
assert recovery["archives"] == [{"name": "config", "config_map": "{{ instance }}-config"}]
assert recovery["database"] == "{{ k8s_database_step | default({}) }}"
assert "stop" not in recovery
step = next(
    t for t in deploy
    if str(t.get("ansible.builtin.include_tasks", "")).endswith("kubernetes-recovery-step.yml")
)
assert step["vars"]["k8s_database_step_source"] == "namespace-server"

# ── Restore dispatches to the shared Job, which loads into the running server ──────────
dispatch = load("ansible/roles/redis/tasks/restore.yml")
assert any(str(t.get("ansible.builtin.include_tasks", "")) == "restore-kubernetes.yml" for t in dispatch)
assert any(str(t.get("ansible.builtin.include_tasks", "")) == "restore-guest.yml" for t in dispatch)
restore = load("ansible/roles/redis/tasks/restore-kubernetes.yml")
job = next(
    t for t in restore if str(t.get("ansible.builtin.include_tasks", "")).endswith("recovery-restore.yml")
)
spec = job["vars"]["k8s_recovery"]
assert spec["live_server"] is True and spec["stop"] == []
assert spec["restart"] == ["{{ restore_target }}"]
assert spec["archives"] == [{"name": "config", "config_map": "{{ restore_target }}-config"}]

# ── The server step: the data set as an RDB beside its ACL users ───────────────────────
step_tasks = load("ansible/tasks/database/kubernetes-recovery-step.yml")
server_block = next(t for t in step_tasks if t.get("when") == "k8s_database_step_source == 'namespace-server'")
read_task = next(t for t in server_block["block"] if t["name"].endswith("Read the server"))
variables = {
    "k8s_database_step_config": {"app": {"image": "redis:7", "port": 6380}},
    "k8s_database_step_instance": "cache", "k8s_database_step_root_password": "x",
}
templar = Templar(loader=DataLoader(), variables={**variables, **read_task["vars"]})
fact = templar.template(read_task["ansible.builtin.set_fact"], fail_on_undefined=True)
assert fact["_kds"]["engine"] == "redis" and fact["_kds"]["user"] == "default", fact
assert " ".join(fact["_kds"]["describe"].split()).startswith("the whole Redis server cache")
describe = next(t for t in step_tasks if t["name"].endswith("Describe the server step"))
step_spec = {k: v for k, v in describe["ansible.builtin.set_fact"]["k8s_database_step"].items()
             if k != "secret_data"}
step_fact = Templar(loader=DataLoader(), variables={"_kds": fact["_kds"]}).template(
    step_spec, fail_on_undefined=True)
assert step_fact["env"] == {
    "DB_ENGINE": "redis", "DB_HOST": "cache", "DB_PORT": "6380", "DB_USER": "default",
}, step_fact["env"]
assert "redis.rdb" in step_fact["dump"] and "server-load" in step_fact["load"]
client = read("ansible/tasks/database/scripts/database-client.sh")
assert "redis_server()" in client and "--rdb" in client and "REPLICAOF" in client
# The target keeps its own default login: the point's `default` user is never applied.
assert "grep -v '^user default '" in client
subprocess.run(["sh", "-n", str(ROOT / "ansible/tasks/database/scripts/database-client.sh")], check=True)


# ── Firewall: consumers name Redis by redis_host and redis_port ────────────────────────
access = read("ansible/tasks/database/load-consumer-configs.yml")
assert "database_consumer_provider in ['redis', 'influxdb']" in access and "_sql_prefix ~ '_host'" in access

# ── No role-local copy of a shared operation ───────────────────────────────────────────
assert not (ROLE / "templates/kubernetes").exists()
assert not any("kubectl" in p.read_text(encoding="utf-8") and "apply" in p.read_text(encoding="utf-8")
               for p in (ROLE / "tasks").glob("*.yml") if p.name != "kubernetes.yml")
print("Redis keeps the guests as default and runs on Kubernetes through the shared operations")
