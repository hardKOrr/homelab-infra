#!/usr/bin/env python3
"""Guard MariaDB's opt-in Kubernetes workload and its shared database and recovery path.

Checks: guests stay the default, the pod uses the default StorageClass and a MetalLB
LoadBalancer on the ingress address (no Ingress),
the shared database tasks run SQL in the server pod for it, and backup and restore go
through the shared Kubernetes operations and database step.

Guards against: MariaDB on Kubernetes losing the guest default, its LoadBalancer or the shared recovery path.
"""

from pathlib import Path

from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/mariadb"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))


defaults = load("ansible/vars/app-defaults/mariadb.yml")["mariadb_defaults"]
assert defaults["hosting"]["method"] == "native"
# The Deploy path (shim, hooks, consumer access, registry) is in
# gate/proofs/database-backend/test-database-backend-deploy.py.

# ── Manifest ────────────────────────────────────────────────────────────────────────────
context = {
    "instance": "mariadb-test",
    "_mariadb_innodb_buffer_pool_size_mib": 512,
    "_mariadb_config_checksum": "abc",
    "homelabinfra_config": {"timezone": "UTC"},
    "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.10"}},
    "app_config": {
        "app": {"image": "mariadb:11.8", "port": 3307, "storage": 8},
        "kubernetes": {"root_host": "10.42.%"},
    },
}
sys.path.insert(0, str(ROOT / "gate"))
from k8s_workload import render_workload  # noqa: E402

objects = {item["kind"]: item for item in render_workload("mariadb", context)}
assert {"ConfigMap", "PersistentVolumeClaim", "Deployment", "Service"} == set(objects)
pvc = objects["PersistentVolumeClaim"]["spec"]
assert "storageClassName" not in pvc and pvc["resources"]["requests"]["storage"] == "8Gi"
deployment = objects["Deployment"]["spec"]
assert deployment["strategy"]["type"] == "Recreate" and deployment["replicas"] == 1
container = deployment["template"]["spec"]["containers"][0]
env = {e["name"]: e for e in container["env"]}
assert env["MARIADB_ROOT_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "root-password"
assert env["MARIADB_ROOT_HOST"]["value"] == "10.42.%"
assert "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD" not in env
assert "@@skip_networking" in container["readinessProbe"]["exec"]["command"][-1]
assert {m["mountPath"] for m in container["volumeMounts"]} == {"/var/lib/mysql", "/etc/mysql/conf.d"}
service = objects["Service"]
vip = context["homelabinfra_infra"]["kubernetes"]["ingress_vip"]
assert service["spec"]["type"] == "LoadBalancer"
assert service["spec"]["ports"][0]["port"] == 3307 and service["spec"]["ports"][0]["targetPort"] == 3306
assert service["metadata"]["annotations"]["metallb.io/loadBalancerIPs"] == vip
assert service["metadata"]["annotations"]["metallb.io/allow-shared-ip"] == vip
assert "Ingress" not in objects

# A set_fact cannot read a fact it defines itself: the ownership guard's intermediate
# list is a task var, never a sibling key.
guard = load("ansible/tasks/database/guard-other-consumers.yml")[0]
assert "_other_ports" in guard["vars"]
assert "_other_ports" not in guard["ansible.builtin.set_fact"]

# Every use of `stop` in the shared restore either loops over it or measures it, so the
# live server must pass an explicit empty list rather than omit it.
restore_text = read("ansible/tasks/kubernetes/recovery-restore.yml")
assert 'loop: "{{ k8s_recovery.stop }}"' in restore_text
assert "k8s_recovery.stop | length" in restore_text

# A consumer's backup applies into its own namespace after the registered-backend step
# resolved the MariaDB version through the backend's pod: the adapters must hand the
# backend's namespace back in a variable of their own and keep the caller's k8s_namespace.
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

namespace_tasks = load("ansible/tasks/database/resolve-backend-namespace.yml")
final = namespace_tasks[-1]["ansible.builtin.set_fact"]
variables = {
    "k8s_namespace": "app-mariadb",  # as derive-namespace.yml left it for the backend
    "_database_caller_namespace": "app-wordpress",
}
rendered = {key: Templar(loader=DataLoader(), variables=variables).template(value)
            for key, value in final.items()}
assert rendered == {"database_backend_namespace": "app-mariadb", "k8s_namespace": "app-wordpress"}
for adapter in ("providers/database/_mysql-compatible/backend-sql.yml",
                "database/guard-app-database.yml"):
    adapter_text = read(f"ansible/tasks/{adapter}")
    assert "resolve-backend-namespace.yml" in adapter_text, adapter
    assert '"{{ k8s_namespace }}"' not in adapter_text, adapter
print('mariadb-kubernetes behavior checks passed')
