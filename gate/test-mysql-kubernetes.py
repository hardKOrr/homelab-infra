#!/usr/bin/env python3
"""Guard MySQL's opt-in Kubernetes workload and its shared database and recovery path.

Checks: guests stay the default, the pod uses the default StorageClass and a MetalLB
LoadBalancer on the ingress address (no Ingress),
the shared database tasks run SQL in the server pod for it, and backup and restore go
through the shared Kubernetes operations and database step.

Guards against: MySQL on Kubernetes losing the guest default, its LoadBalancer or the shared recovery path.
"""

from pathlib import Path

from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/mysql"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))


defaults = load("ansible/vars/app-defaults/mysql.yml")["mysql_defaults"]
assert defaults["hosting"]["method"] == "native"
# The Deploy path (shim, hooks, consumer access, registry) is in
# gate/proofs/database-backend/test-database-backend-deploy.py.

# ── Manifest ────────────────────────────────────────────────────────────────────────────
context = {
    "instance": "mysql-test",
    "_mysql_innodb_buffer_pool_size_mib": 512,
    "_mysql_config_checksum": "abc",
    "homelabinfra_config": {"timezone": "UTC"},
    "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.10"}},
    "app_config": {
        "app": {"image": "mysql:8.4", "port": 3307, "storage": 8},
        "kubernetes": {"root_host": "10.42.%"},
    },
}
sys.path.insert(0, str(ROOT / "gate"))
from k8s_workload import render_workload  # noqa: E402

objects = {item["kind"]: item for item in render_workload("mysql", context)}
assert {"ConfigMap", "PersistentVolumeClaim", "Deployment", "Service"} == set(objects)
pvc = objects["PersistentVolumeClaim"]["spec"]
assert "storageClassName" not in pvc and pvc["resources"]["requests"]["storage"] == "8Gi"
deployment = objects["Deployment"]["spec"]
assert deployment["strategy"]["type"] == "Recreate" and deployment["replicas"] == 1
container = deployment["template"]["spec"]["containers"][0]
env = {e["name"]: e for e in container["env"]}
assert env["MYSQL_ROOT_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "root-password"
assert env["MYSQL_ROOT_HOST"]["value"] == "10.42.%"
assert "MYSQL_ALLOW_EMPTY_PASSWORD" not in env
assert "@@skip_networking" in container["readinessProbe"]["exec"]["command"][-1]
assert {m["mountPath"] for m in container["volumeMounts"]} == {"/var/lib/mysql", "/etc/mysql/conf.d"}
# A volume root may hold lost+found, which MySQL's first initialization refuses.
assert {m["name"]: m.get("subPath") for m in container["volumeMounts"]}["data"] == "data"
service = objects["Service"]
vip = context["homelabinfra_infra"]["kubernetes"]["ingress_vip"]
assert service["spec"]["type"] == "LoadBalancer"
assert service["spec"]["ports"][0]["port"] == 3307 and service["spec"]["ports"][0]["targetPort"] == 3306
assert service["metadata"]["annotations"]["metallb.io/loadBalancerIPs"] == vip
assert service["metadata"]["annotations"]["metallb.io/allow-shared-ip"] == vip
assert "Ingress" not in objects

# The consumer loop's variable must be the one the included file reads: resolve every
# variable of its tasks for one consumer, with only that loop variable and the inputs given.
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

consumer_tasks = load("ansible/tasks/database/open-consumer-access.yml")[0]["block"]
consumer_loop = next(task for task in consumer_tasks
                     if task.get("ansible.builtin.include_tasks") == "open-one-consumer-access.yml")
loop_var = consumer_loop["loop_control"]["loop_var"]
templar = Templar(loader=DataLoader(), variables={loop_var: "bookstack", "instance": "mysql-test",
                                               "_sql_consumer_k8s": False})
for task in load("ansible/tasks/database/open-one-consumer-access.yml"):
    values = [task["name"], *task.get("vars", {}).values()]
    values = [v for v in values if "_consumer_guest" not in str(v) and "database_consumer_provider" not in str(v)]
    for value in values:
        assert "_mariadb_consumer" not in str(value)
        templar.template(value, fail_on_undefined=True)
# A fresh namespace-server invocation has no `_kds`: the fact it sets must not read itself.
step_tasks = load("ansible/tasks/database/kubernetes-recovery-step.yml")
server_block = next(t for t in step_tasks if t.get("when") == "k8s_database_step_source == 'namespace-server'")
read_task = next(t for t in server_block["block"] if t["name"].endswith("Read the server"))
resolve_task = next(t for t in server_block["block"] if t["name"].endswith("Resolve the server's facts"))
for engine, image, label in (("mysql", "mysql:8.4", "the whole MySQL server"),
                             ("mariadb", "mariadb:11.8", "the whole MariaDB server")):
    # What providers/database.yml sets from the role's k8s_database_step_engine.
    folder = ROOT / "ansible/tasks/providers/database" / engine
    info = yaml.safe_load((folder / "provider.yml").read_text(encoding="utf-8"))
    variables = {"k8s_database_step_config": {"app": {"image": image, "port": 3306}},
                 "k8s_database_step_instance": "db", "k8s_database_step_root_password": "x",
                 "database_engine_info": info | {"name": engine, "dir": str(folder)}}
    server = Templar(loader=DataLoader(), variables=variables).template(
        resolve_task["ansible.builtin.set_fact"], fail_on_undefined=True)["_kds_server"]
    assert server["root_hosts"] is True and server["user"] == "root", server
    fact = Templar(loader=DataLoader(), variables={**variables, "_kds_server": server}).template(
        read_task["ansible.builtin.set_fact"], fail_on_undefined=True)["_kds"]
    assert fact["engine"] == engine and fact["file"] == f"{engine}.sql", fact
    assert " ".join(fact["describe"].split()).startswith(label), fact["describe"]
print("MySQL keeps the guests as default and runs on Kubernetes through the shared operations")

