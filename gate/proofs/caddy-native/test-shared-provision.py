#!/usr/bin/env python3
"""Caddy keeps its playbook and delegates native provisioning to the shared role."""
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

plays = yaml.safe_load((ROOT / "ansible/playbooks/apps/caddy.yml").read_text())
steps = [task for task in plays[0]["tasks"]
         if task.get("ansible.builtin.include_role", {}).get("name") == "_template-native"]
assert len(steps) == 1, "Caddy must include shared native provisioning once"
step = steps[0]
assert step["ansible.builtin.include_role"]["tasks_from"] == "provision"
assert step["vars"]["native_guest_network_app"] == "caddy"
assert step["when"] == "app_config.hosting.method | default('native') == 'native'"
role = ROOT / "ansible/roles/caddy"
assert not (role / "tasks" / ("provision-" + "native.yml")).exists()
print("Caddy native provisioning: shared role, Caddy network, native-only branch")
