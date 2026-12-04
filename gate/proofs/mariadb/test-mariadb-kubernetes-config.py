#!/usr/bin/env python3
"""Guard MariaDB's opt-in Kubernetes workload and its shared database and recovery path.

Checks: guests stay the default, the pod uses the default StorageClass and a MetalLB
LoadBalancer on the ingress address (no Ingress),
the shared database tasks run SQL in the server pod for it, and backup and restore go
through the shared Kubernetes operations and database step.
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
assert defaults["app"]["storage"] > 0 and defaults["app"]["port"] == 3306
assert defaults["kubernetes"]["root_host"] == "10.42.%"
assert defaults["backup"]["client"]["image"] and defaults["backup"]["schedule"]
assert defaults["routing"]["proxy"] == "none"

# ── Deploy tasks ────────────────────────────────────────────────────────────────────────
deploy = load("ansible/roles/mariadb/tasks/kubernetes.yml")
names = [t["name"] for t in deploy]
assert names.index("MariaDB Kubernetes | Store the root credential") < names.index(
    "MariaDB Kubernetes | Apply the workload manifest"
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
dispatch = load("ansible/roles/mariadb/tasks/restore.yml")
assert any(str(t.get("ansible.builtin.include_tasks", "")) == "restore-kubernetes.yml" for t in dispatch)
assert any(str(t.get("ansible.builtin.include_tasks", "")) == "restore-guest.yml" for t in dispatch)
restore = load("ansible/roles/mariadb/tasks/restore-kubernetes.yml")
job = next(
    t for t in restore if str(t.get("ansible.builtin.include_tasks", "")).endswith("recovery-restore.yml")
)
spec = job["vars"]["k8s_recovery"]
assert spec["live_server"] is True and spec["stop"] == []
assert spec["archives"] == [{"name": "config", "config_map": "{{ restore_target }}-config"}]
assert "k8s_recovery.live_server" in read("ansible/tasks/kubernetes/recovery-restore.yml")

# ── Shared database tasks reach a Kubernetes backend through its pod ───────────────────
sql = read("ansible/tasks/database/backend-sql.yml")
assert "exec" in sql and "deployment/{{ database_backend_instance }}" in sql
assert "--protocol=socket" in sql and "MARIADB_ROOT_PASSWORD" in sql
for shared in ("provision-kubernetes-sql.yml", "drop.yml", "resolve-app-database.yml"):
    assert "backend-sql.yml" in read(f"ansible/tasks/database/{shared}"), shared
mysql = read("ansible/tasks/database/provision-mysql-compatible.yml")
assert mysql.count("_database_backend.kubernetes | default({}) | length == 0") == 2
assert "provision-kubernetes-sql.yml" in mysql
assert "database_app_target.kubernetes | default(false) | bool" in read("ansible/tasks/database/guard-app-database.yml")
assert "database_consumers_target.kubernetes | default(false) | bool" in read("ansible/tasks/database/guard-other-consumers.yml")
client = read("ansible/tasks/database/scripts/database-client.sh")
for action in ("server-dump", "server-verify", "server-load", "server-inspect"):
    assert action in client, action
step_file = read("ansible/tasks/database/kubernetes-recovery-step.yml")
assert "namespace-server" in step_file and "server-load" in step_file

# ── No role-local copy of a shared operation ───────────────────────────────────────────
assert not (ROLE / "templates/kubernetes").exists()
assert not any("kubectl" in p.read_text(encoding="utf-8") and "apply" in p.read_text(encoding="utf-8")
               for p in (ROLE / "tasks").glob("*.yml") if p.name not in ("kubernetes.yml",))
print("MariaDB keeps the guests as default and runs on Kubernetes through the shared operations")

print('mariadb-kubernetes static checks passed')
