#!/usr/bin/env python3
"""Check PBS's Kubernetes manifest, wiring and static recovery inputs.

gate/test-pbs-kubernetes.py runs the behavior."""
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


volumes = (ROLE / "tasks/retained-volumes.yml").read_text()
assert "Refuse a fresh claim that could bind another instance" in volumes
assert "_pbs_k8s_bound | combine" in volumes, "an existing claim keeps its volumeName on every apply"
for name in ("api-call.yml", "api-wait.yml"):
    assert "pbs_container_port" in (ROLE / "tasks" / name).read_text(), name

deploy = (ROLE / "tasks/kubernetes.yml").read_text()
assert "tasks/kubernetes/apply-manifest.yml" in deploy
assert deploy.index("Require the standard PBS port") < deploy.index("apply-manifest.yml")
tasks = yaml.safe_load(deploy)
sched = (ROLE / "tasks/schedule-backup.yml").read_text()
backup = next(t for t in yaml.safe_load(sched) if "Schedule the application backup" in t["name"])
assert backup["vars"]["k8s_recovery"]["archives"] == [{"name": "config", "claim": "{{ instance }}-config"}]
restore = yaml.safe_load((ROLE / "tasks/restore-kubernetes.yml").read_text())[0]
recovery = restore["vars"]["k8s_recovery"]
assert restore["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/recovery-restore.yml")
assert recovery["archives"][0]["claim"] == "{{ restore_target }}-config" and recovery["stop"] == ["{{ restore_target }}"]
# The default password is replaced over the pod's loopback, before any Service exists.
assert "pbs_api_via_pod: true" in deploy
assert deploy.index("Replace the image's default administrator password") < deploy.index("Publish the listener")
assert "_pbs_k8s_keep_open" in deploy and "pbspbs" in deploy
assert "--for=jsonpath={.status.phase}=Available" in (ROLE / "tasks/retained-volumes.yml").read_text()
assert deploy.index("bind-check.yml") < deploy.index("Deploy the workload")
assert "retained-volumes.yml" in deploy and "recovery-backup.yml" not in deploy
sched = (ROLE / "tasks/schedule-backup.yml").read_text()
assert "tasks/kubernetes/recovery-backup.yml" in sched
play = (ROOT / "ansible/playbooks/apps/pbs.yml").read_text()
assert play.index("Configure datastore, backup job and notifications") < play.index("tasks_from: schedule-backup")
assert "restore-kubernetes.yml" in (ROLE / "tasks/restore.yml").read_text()

# A PBS restoring its own configuration reads the recovery point from itself: the archive is
# staged onto the claim while the pod runs, and the Job after the stop only moves it into place.
assert recovery["stage_first"] is True
shared = (ROOT / "ansible/tasks/kubernetes/recovery-restore.yml").read_text()
assert shared.index("Stage the archives onto the target's volumes") < shared.index("Stop the target application")
staging_render = next(task for task in yaml.safe_load(shared) if task["name"] == "k8s restore | Render the staging Job")
assert staging_render["vars"] == {"k8s_restore_job": "{{ _kr_stage_identity }}"}
restore_env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROOT / "ansible/templates/kubernetes"),
                                 undefined=jinja2.StrictUndefined, extensions=["jinja2.ext.do"])
restore_env.filters["bool"] = bool
restore_env.filters["to_json"] = env.filters["to_json"]
client = {"image": "img", "key_url": "u", "repository": "r", "suite": "s", "component": "c"}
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

# The API calls Deploy shares with the other methods must delegate to the cluster node.
for name in ("token.yml", "api-wait.yml", "api-call.yml", "register-reused-datastore.yml"):
    for task in yaml.safe_load((ROLE / "tasks" / name).read_text()):
        for item in [task, *task.get("block", []), *task.get("rescue", [])]:
            if "ansible.builtin.uri" in item or "ansible.builtin.command" in item:
                assert "pbs_exec_host" in item.get("delegate_to", ""), (name, item["name"])

playbook = (ROOT / "ansible/playbooks/apps/pbs.yml").read_text()
assert "tasks_from: kubernetes" in playbook and "tasks/kubernetes/open-app-access.yml" in playbook
print("PBS Kubernetes method renders as expected.")
sys.exit(0)
