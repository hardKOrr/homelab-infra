#!/usr/bin/env python3
"""Ntfy's credential item: only the platform instance uses the shared notifications item; a second instance gets its own.

Guards against: a second instance overwriting the platform's shared notifications credential item.
"""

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
ROLE = ROOT / "ansible/roles/ntfy"
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
init_plugin_loader()


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def render(text, variables):
    return Templar(loader=DataLoader(), variables=variables).template(text)


ntfy_defaults = yaml.safe_load(read("ansible/roles/ntfy/defaults/main.yml"))
for name, item in (("ntfy", "homelab-infra/notifications"), ("ntfy-test", "homelab-infra/apps/ntfy-test")):
    assert render(ntfy_defaults["ntfy_vault_item"], {**ntfy_defaults, "instance": name}).strip() == item

print('ntfy-kubernetes behavior checks passed')
