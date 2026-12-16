#!/usr/bin/env python3
"""Run database-client.sh against influx and curl shims: a failed backup leaves no archive and a failed restore returns an error.

The static assertions are in gate/proofs/influxdb/test-influxdb-kubernetes-config.py.

Guards against: a failed InfluxDB backup that leaves an archive, or a failed restore that reports success.
"""

import os
from pathlib import Path
import subprocess
import tempfile

from jinja2 import Environment, StrictUndefined
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/influxdb"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))


script = ROOT / "ansible/tasks/database/scripts/database-client.sh"

# ── The server step: `influx backup` as one tar ────────────────────────────────────────
step_tasks = load("ansible/tasks/database/kubernetes-recovery-step.yml")
server_block = next(t for t in step_tasks if t.get("when") == "k8s_database_step_source == 'namespace-server'")
read_task = next(t for t in server_block["block"] if t["name"].endswith("Read the server"))
variables = {
    "k8s_database_step_config": {"app": {"image": "influxdb:2.7", "port": 8087}},
    "k8s_database_step_instance": "tsdb", "k8s_database_step_root_password": "target-token",
    "k8s_database_step_restored_password": "source-token",
}
# The role names its server facts; the step adds the shared client script.
init_plugin_loader()
role_step = next(t for t in load("ansible/roles/influxdb/tasks/kubernetes.yml")
                 if "k8s_database_step_server" in t.get("vars", {}))
resolve_task = next(t for t in server_block["block"] if t["name"].endswith("Resolve the server's facts"))
server = Templar(loader=DataLoader(), variables={
    **variables, "k8s_database_step_server": role_step["vars"]["k8s_database_step_server"],
    "ansible_search_path": [str(ROOT / "ansible/tasks/database")],
}).template(resolve_task["ansible.builtin.set_fact"], fail_on_undefined=True)["_kds_server"]
assert server["client"] == script.read_text(encoding="utf-8").rstrip("\n")
templar = Templar(loader=DataLoader(), variables={**variables, "_kds_server": server})
fact = templar.template(read_task["ansible.builtin.set_fact"], fail_on_undefined=True)
assert fact["_kds"]["engine"] == "influxdb", fact
assert " ".join(fact["_kds"]["describe"].split()).startswith("the whole InfluxDB server tsdb")
describe = next(t for t in step_tasks if t["name"].endswith("Describe the server step"))
raw_step = describe["ansible.builtin.set_fact"]["k8s_database_step"]
# The client script travels in secret_data through a file lookup, which Templar lacks here.
step_spec = {k: v for k, v in raw_step.items() if k != "secret_data"}
step_fact = Templar(loader=DataLoader(), variables={**variables, "_kds": fact["_kds"]}).template(
    step_spec, fail_on_undefined=True)
assert step_fact["env"] == {
    "DB_ENGINE": "influxdb", "DB_HOST": "tsdb", "DB_PORT": "8087", "DB_USER": "operator",
}, step_fact["env"]
assert step_fact["secret_env"] == {"DB_PASSWORD": "db-password", "DB_RESTORED_PASSWORD": "restored-password"}
assert "'restored-password': k8s_database_step_restored_password" in raw_step["secret_data"]
assert "influxdb.tar" in step_fact["dump"] and "server-load" in step_fact["load"]
without = Templar(loader=DataLoader(), variables={**variables, "k8s_database_step_restored_password": "",
                                                  "_kds": fact["_kds"]}).template(
    step_spec, fail_on_undefined=True)
assert without["secret_env"] == {"DB_PASSWORD": "db-password"}

# ── The client drives influx and fails when it fails ───────────────────────────────────
with tempfile.TemporaryDirectory(prefix="influxdb-client-") as tmp:
    bin_dir = Path(tmp)
    (bin_dir / "influx").write_text(
        '#!/bin/sh\necho "$*" >> "$CALLS"\n'
        '[ "$1" = "$FAIL_ON" ] && exit 1\n'
        'if [ "$1" = backup ]; then echo m > "$2/1.manifest"; fi\nexit 0\n')
    (bin_dir / "curl").write_text(
        '#!/bin/sh\nprintf \'{"buckets":[{"orgID":"a"},{"orgID":"a"}]}\'\n')
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    calls = bin_dir / "calls"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DB_ENGINE": "influxdb",
           "DB_HOST": "tsdb", "DB_PORT": "8086", "DB_USER": "operator", "DB_PASSWORD": "tok", "CALLS": str(calls)}

    def run(action, fail_on="NONE", *args):
        return subprocess.run(["sh", str(script), action, *args], env={**env, "FAIL_ON": fail_on},
                              capture_output=True, text=True, timeout=120)

    point = bin_dir / "influxdb.tar"
    assert run("server-dump", "NONE", str(point)).returncode == 0 and point.stat().st_size > 0
    assert run("server-dump", "backup", str(bin_dir / "bad.tar")).returncode != 0
    assert not (bin_dir / "bad.tar").exists()
    assert run("server-verify", "NONE", str(point)).returncode == 0
    (bin_dir / "empty.tar").write_bytes(b"")
    assert run("server-verify", "NONE", str(bin_dir / "empty.tar")).returncode != 0
    calls.write_text("")
    assert run("server-load", "NONE", str(point)).returncode == 0
    restore_call = calls.read_text().strip()
    assert restore_call.startswith("restore ") and "--full" in restore_call and "--token tok" in restore_call
    assert run("server-load", "restore", str(point)).returncode != 0
    assert run("server-inspect").stdout.strip() == "2 buckets"


# ── Firewall: consumers name InfluxDB by influxdb_host and influxdb_port ───────────────
access = read("ansible/tasks/database/load-consumer-configs.yml")
assert "'influxdb']" in access and "_sql_prefix ~ '_host'" in access
consumer = load("ansible/tasks/database/open-one-consumer-access.yml")
hosting = next(t["ansible.builtin.set_fact"]["_sql_consumer_k8s"] for t in consumer
               if "_sql_consumer_k8s" in t.get("ansible.builtin.set_fact", {}))
guest = consumer[-1]["vars"]["_consumer_guest"]
for method, expected in [("kubernetes", True), ("native", False), ("docker", False),
                         (None, False)]:
    configs = {"bookstack": {"hosting": {"method": method}}} if method else {}
    variables = {"_sql_consumer": "bookstack", "_sql_consumer_configs": configs}
    resolved = Templar(loader=DataLoader(), variables=variables).template(hosting)
    assert resolved is expected, resolved
    variables = {"_sql_consumer_k8s": resolved, "tag_group_name": "old",
                 "groups": {"old": ["retained-one", "retained-two"] if expected else ["guest"]}}
    target = Templar(loader=DataLoader(), variables=variables).template(guest)
    assert target == ("" if expected else "guest"), target
assert consumer[-2]["when"] == "not (_sql_consumer_k8s | bool)"

# The drill reaches Kubernetes through the VIP, and guest methods through their host.
canary_tasks = yaml.safe_load((ROLE / "tasks/canary.yml").read_text())
api_inputs = next(t["ansible.builtin.set_fact"] for t in canary_tasks
                  if t["name"].endswith("Resolve API inputs"))
for kind, address in [("kubernetes", "192.0.2.30"), ("native", "192.0.2.40"),
                      ("docker", "192.0.2.40")]:
    result = Templar(loader=DataLoader(), variables={
        "_rat_kind": kind, "_rat_host": "target",
        "hostvars": {"target": {"ansible_host": "192.0.2.40"}},
        "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.30"}},
        "app_config": {"app": {"port": 8086}},
    }).template(api_inputs["_canary_url"], fail_on_undefined=True)
    assert result == f"http://{address}:8086", result

print('influxdb-kubernetes behavior checks passed')
