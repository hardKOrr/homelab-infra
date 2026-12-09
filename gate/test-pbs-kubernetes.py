#!/usr/bin/env python3
"""Render PBS's manifest with the listener closed and open, and parse the API answer task's JSON and plain-text 401 responses.

The static assertions are in gate/proofs/pbs/test-pbs-kubernetes-config.py.

Guards against: the manifest exposing the listener when closed, or the API answer task mis-parsing a 401.
"""
import json
import sys
from pathlib import Path

import jinja2
from jinja2.nativetypes import NativeEnvironment
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/pbs"
env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROLE / "templates"), undefined=jinja2.StrictUndefined)
env.filters["quote"] = lambda text: "'" + str(text) + "'"
env.filters["to_json"] = lambda value: __import__("json").dumps(value)
env.filters["bool"] = bool
defaults = yaml.safe_load((ROOT / "ansible/vars/app-defaults/pbs.yml").read_text())["pbs_defaults"]
assert "kubernetes" in defaults["hosting"]["supported"] and defaults["hosting"]["method"] == "native"


def render(open_listener):
    text = env.get_template("manifest.yaml.j2").render(
        instance="pbs", app_config=defaults, pbs_backup_uid=34, pbs_container_port=8007, pbs_listener_open=open_listener,
        homelabinfra_config={"infrastructure": {"backups": {"datastore_path": "/mnt/backup"}}},
        homelabinfra_infra={"kubernetes": {"ingress_vip": "192.0.2.50"}},
    )
    return [doc for doc in yaml.safe_load_all(text) if doc]


closed = render(False)
kinds = [(doc["kind"], doc["metadata"]["name"]) for doc in closed]
assert kinds == [("PersistentVolumeClaim", "pbs-config"), ("PersistentVolumeClaim", "pbs-state"),
                 ("PersistentVolumeClaim", "pbs-datastore"), ("NetworkPolicy", "pbs-listener"), ("Deployment", "pbs")], \
    "no Service selects the pod while the factory password is valid: " + str(kinds)
bound = yaml.safe_load_all(env.get_template("manifest.yaml.j2").render(
    instance="pbs", app_config=defaults, pbs_backup_uid=34, pbs_container_port=8007, pbs_listener_open=False,
    pbs_retained_volumes={"datastore": "pvc-1234"},
    homelabinfra_config={"infrastructure": {"backups": {"datastore_path": "/mnt/backup"}}},
    homelabinfra_infra={"kubernetes": {"ingress_vip": "192.0.2.50"}}))
claims = {d["metadata"]["name"]: d["spec"] for d in bound if d and d["kind"] == "PersistentVolumeClaim"}
assert claims["pbs-datastore"]["volumeName"] == "pvc-1234" and "volumeName" not in claims["pbs-config"]
assert all("storageClassName" not in doc["spec"] for doc in closed if doc["kind"] == "PersistentVolumeClaim"), \
    "PBS uses the cluster's default StorageClass"
deployment = next(doc for doc in closed if doc["kind"] == "Deployment")["spec"]
assert deployment["strategy"]["type"] == "Recreate"
pod = deployment["template"]["spec"]
mounts = {m["name"]: m["mountPath"] for m in pod["containers"][0]["volumeMounts"]}
assert mounts["datastore"] == "/mnt/backup" and mounts["config"] == "/etc/proxmox-backup", mounts
assert "chmod 0755 '/mnt/backup'" in pod["initContainers"][0]["command"][2]

assert next(d for d in closed if d["kind"] == "NetworkPolicy")["spec"]["ingress"] == []
only = [d["kind"] for d in yaml.safe_load_all(env.get_template("manifest.yaml.j2").render(
    instance="pbs", app_config=defaults, pbs_backup_uid=34, pbs_container_port=8007, pbs_listener_open=False,
    pbs_claims_only=True, homelabinfra_config={"infrastructure": {"backups": {"datastore_path": "/mnt/backup"}}},
    homelabinfra_infra={"kubernetes": {"ingress_vip": "192.0.2.50"}})) if d]
assert only == ["PersistentVolumeClaim"] * 3, only
binder = yaml.safe_load(env.get_template("bind-job.yaml.j2").render(instance="pbs", app_config=defaults))
mounts = binder["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
assert binder["spec"]["template"]["spec"]["containers"][0]["command"] == ["true"], "command is a string array"
assert len(mounts) == 3 and all(m["readOnly"] for m in mounts), "the binder never writes to a volume"
opened = render(True)
assert next(d for d in opened if d["kind"] == "NetworkPolicy")["spec"]["ingress"] == [{}]
lan = next(doc for doc in opened if doc["metadata"]["name"] == "pbs-lan")
assert lan["spec"]["type"] == "LoadBalancer" and lan["spec"]["ports"][0]["port"] == 8007, lan
assert lan["metadata"]["annotations"]["metallb.io/loadBalancerIPs"] == "192.0.2.50"
assert not any(doc["kind"] == "Ingress" for doc in opened)

api = yaml.safe_load((ROLE / "tasks/api-call.yml").read_text())
collect = next(task for task in api if task["name"] == "PBS API | Collect the answer")
native = NativeEnvironment(undefined=jinja2.StrictUndefined)
native.filters.update(bool=bool, from_json=json.loads)
for lines, expected in (
    (["authentication failed", "401"], {"status": 401, "json": {}}),
    (['{"data": {"ticket": "example"}}', "200"], {"status": 200, "json": {"data": {"ticket": "example"}}}),
):
    execution = {"stdout_lines": lines}
    values = {key: native.from_string(source).render(_pbs_call_exec=execution)
              for key, source in collect["vars"].items()}
    assert native.from_string(collect["ansible.builtin.set_fact"]["pbs_call"]).render(
        pbs_api_via_pod=True, **values) == expected

restore = yaml.safe_load((ROLE / "tasks/restore-kubernetes.yml").read_text())[0]
recovery = restore["vars"]["k8s_recovery"]
# A PBS restoring its own configuration reads the recovery point from itself: the archive is
# staged onto the claim while the pod runs, and the Job after the stop only moves it into place.
assert recovery["stage_first"] is True
shared = (ROOT / "ansible/tasks/kubernetes/recovery-restore.yml").read_text()
assert shared.index("Stage the archives onto the target's volumes") < shared.index("Stop the target application")
staging_render = next(task for task in yaml.safe_load(shared) if task["name"] == "k8s restore | Render the staging Job")
assert staging_render["vars"] == {"k8s_restore_job": "{{ _kr_stage_identity }}"}
restore_env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROOT / "ansible/templates/kubernetes"),
                                 undefined=jinja2.StrictUndefined, extensions=["jinja2.ext.do"])
restore_env.globals.update(yaml.safe_load((ROOT / "ansible/vars/pbs-client.yml").read_text()))
restore_env.filters["bool"] = bool
restore_env.filters["to_json"] = env.filters["to_json"]
client = {"image": "img", "key_url": "u", "repository": "r", "suite": "bookworm", "component": "c"}
base = {"target": "pbs", "timeout": 900, "secret": "pbs-restore", "backup_id": "pbs", "snapshot": "host/pbs/x",
        "scratch_gi": 2, "client": client, "database": {}, "stage_first": True,
        "before_replace": "echo preserve-current-identity",
        "archives": [{"name": "config", "claim": "pbs-config", "owner": "34:34"}]}
for mode in ("stage", "restore"):
    job = yaml.safe_load(restore_env.get_template("recovery-restore.yaml.j2").render(
        k8s_restore_job={**base, "mode": mode, "job_name": "pbs-" + mode},
        _kr={**base, "mode": "restore", "job_name": "pbs-restore"},
        k8s_pbs_repository="t@pbs:s", k8s_pbs_fingerprint="f"))
    assert job["metadata"]["name"] == "pbs-" + mode
    containers = job["spec"]["template"]["spec"]["containers"]
    script = containers[0]["args"][0]
    if mode == "stage":
        assert "restore \"${SNAPSHOT}\" config.pxar /volumes/config/.restore-stage" in script
        assert "preserve-current-identity" not in script
    else:
        assert "config.pxar" not in script and "mv {} /volumes/config/" in script, script
        assert script.index("preserve-current-identity") < script.index("find /volumes/config")

print('pbs-kubernetes behavior checks passed')
