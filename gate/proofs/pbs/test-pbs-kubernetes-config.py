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

# The API calls Deploy shares with the other methods must delegate to the cluster node.
for name in ("token.yml", "api-wait.yml", "api-call.yml", "register-reused-datastore.yml"):
    for task in yaml.safe_load((ROLE / "tasks" / name).read_text()):
        for item in [task, *task.get("block", []), *task.get("rescue", [])]:
            if "ansible.builtin.uri" in item or "ansible.builtin.command" in item:
                assert "pbs_exec_host" in item.get("delegate_to", ""), (name, item["name"])

playbook = (ROOT / "ansible/playbooks/apps/pbs.yml").read_text()
for method in ("native", "docker"):
    provision = yaml.safe_load((ROLE / "tasks" / f"provision-{method}.yml").read_text())
    assert not any(t.get("ansible.builtin.include_role", {}).get("tasks_from") == "kubernetes"
                   for t in provision), "guest provisioning leaves the cluster method to its own play"
assert "tasks_from: kubernetes" in playbook and "tasks/kubernetes/open-app-access.yml" in playbook
print("PBS Kubernetes method renders as expected.")
sys.exit(0)
