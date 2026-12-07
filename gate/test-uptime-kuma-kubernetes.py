#!/usr/bin/env python3
"""Uptime Kuma's credential item: the platform instance uses the shared monitoring item; a secondary instance gets its own.

Guards against: the platform Uptime Kuma instance not using the shared monitoring credential item."""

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


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def render(source, variables):
    return Templar(loader=DataLoader(), variables=variables).template(source)


def task_named(tasks, name):
    return next(task for task in tasks if task.get("name") == name)


kuma_defaults = yaml.safe_load(read("ansible/roles/uptime-kuma/defaults/main.yml"))
for name, item in (("uptime-kuma", "homelab-infra/monitoring"), ("uptime-kuma-test", "homelab-infra/apps/uptime-kuma-test")):
    assert render(kuma_defaults["uptime_kuma_vault_item"], {**kuma_defaults, "instance": name}).strip() == item

print('uptime-kuma-kubernetes behavior checks passed')
