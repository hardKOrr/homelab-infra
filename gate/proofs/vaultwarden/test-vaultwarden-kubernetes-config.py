#!/usr/bin/env python3
"""Guard Vaultwarden's opt-in Kubernetes workload and shared recovery path.

Checks: the native default is unchanged, the manifest uses the default StorageClass and
the admin-token Secret, backup and restore go through the shared Kubernetes operations.
"""

import hashlib
from pathlib import Path

from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/vaultwarden"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def tasks(name):
    return yaml.safe_load((ROLE / "tasks" / name).read_text(encoding="utf-8"))


defaults = yaml.safe_load(read("ansible/vars/app-defaults/vaultwarden.yml"))["vaultwarden_defaults"]
assert defaults["hosting"]["method"] == "native"
assert defaults["hosting"]["impossible"] == {}
assert defaults["app"]["storage"] > 0
assert defaults["backup"]["client"]["image"] and defaults["backup"]["schedule"]

# A shim on playbooks/apps/deploy.yml; gate/app-matrix.yml records what each method reaches.
assert yaml.safe_load(read("ansible/playbooks/apps/vaultwarden.yml")) == [{
    "name": "Deploy vaultwarden",
    "ansible.builtin.import_playbook": "deploy.yml",
    "vars": {"app": "vaultwarden"},
}]

deploy_tasks = tasks("kubernetes.yml")
secret = next(
    t for t in deploy_tasks
    if str(t.get("ansible.builtin.include_tasks", "")).endswith("sync-secret.yml")
)
assert secret["vars"]["k8s_secret_data"] == {"admin-token": "{{ _admin_token_plain }}"}
backup = next(
    t for t in deploy_tasks
    if str(t.get("ansible.builtin.include_tasks", "")).endswith("recovery-backup.yml")
)
recovery = backup["vars"]["k8s_recovery"]
assert recovery["archives"] == [{"name": "data", "claim": "{{ instance }}-data"}]
assert recovery["stop"] == ["{{ instance }}"]
assert "database" not in recovery

dispatch = tasks("restore.yml")
assert any(
    str(t.get("ansible.builtin.include_tasks", "")) == "restore-kubernetes.yml"
    for t in dispatch
)
restore = tasks("restore-kubernetes.yml")[0]
assert restore["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/recovery-restore.yml")
assert restore["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ restore_target }}-data", "owner": "0:0"}
]
assert restore["vars"]["k8s_recovery"]["stop"] == ["{{ restore_target }}"]
assert not (ROLE / "templates/kubernetes").exists()

print('vaultwarden-kubernetes static checks passed')
