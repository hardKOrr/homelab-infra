#!/usr/bin/env python3
"""Guard Home Assistant's Kubernetes workload, USB pinning and recovery dispatch."""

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
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
init_plugin_loader()
ROLE = "ansible/roles/home-assistant"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def render(text, variables):
    return Templar(loader=DataLoader(), variables=variables).template(text)


defaults = yaml.safe_load(read("ansible/vars/app-defaults/home-assistant.yml"))["home_assistant_defaults"]
assert defaults["hosting"]["method"] == "docker"
assert defaults["app"]["config_storage"] > 0
assert defaults["backup"]["client"]["image"] and defaults["backup"]["encryption"] == "none"

# Deploy is the shared deploy.yml; Kubernetes takes its shared steps and the role's
# kubernetes.yml, every guest form goes through the deploy-provision hook.
provision = yaml.safe_load(read(f"{ROLE}/tasks/deploy-provision.yml"))
assert provision[0]["when"] == "app_config.hosting.method in ['docker', 'native']"
# Templates resolve by basename only inside the role's context.
for name in ("manifest.yaml.j2", "secrets.yaml.j2", "configuration.yaml.j2"):
    assert (ROOT / ROLE / "templates" / name).is_file()
vm = next(t for t in yaml.safe_load(read(f"{ROLE}/tasks/deploy-prepare.yml"))
          if t["name"].endswith("Assert the explicit VM and optional USB contract"))
assert vm["when"] == "app_config.hosting.method == 'docker'"

tasks = yaml.safe_load(read(f"{ROLE}/tasks/kubernetes.yml"))
attach = next(t for t in tasks if "attach-usb-passthrough.yml" in t.get("ansible.builtin.include_tasks", ""))
assert "length > 0" in attach["when"]
backup = next(t for t in tasks if "recovery-backup.yml" in t.get("ansible.builtin.include_tasks", ""))
assert backup["vars"]["k8s_recovery"]["archives"] == [{"name": "data", "claim": "{{ instance }}-config"}]
assert backup["vars"]["k8s_recovery"]["stop"] == ["{{ instance }}"]

dispatch = yaml.safe_load(read(f"{ROLE}/tasks/restore.yml"))
assert {t.get("ansible.builtin.include_tasks") for t in dispatch} >= {
    "restore-kubernetes.yml", "restore-guest.yml"}
restore = yaml.safe_load(read(f"{ROLE}/tasks/restore-kubernetes.yml"))
shared = next(t for t in restore if "recovery-restore.yml" in t.get("ansible.builtin.include_tasks", ""))
assert shared["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ restore_target }}-config", "owner": "0:0"}]
assert shared["vars"]["k8s_recovery"]["stop"] == ["{{ restore_target }}"]

print('home-assistant-kubernetes static checks passed')
