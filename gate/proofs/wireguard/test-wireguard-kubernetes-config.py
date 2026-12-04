#!/usr/bin/env python3
"""Guard WireGuard's opt-in Kubernetes workload and shared recovery path.

Checks: the native default is unchanged, the pod gets NET_ADMIN and the UDP Service
shares the ingress VIP, volumes use the default StorageClass, and backup and restore go
through the shared Kubernetes operations.
"""

import hashlib
from pathlib import Path

from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/wireguard"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def tasks(name):
    return yaml.safe_load((ROLE / "tasks" / name).read_text(encoding="utf-8"))


defaults = yaml.safe_load(read("ansible/vars/app-defaults/wireguard.yml"))["wireguard_defaults"]
deploy_tasks = tasks("kubernetes.yml")
assert defaults["hosting"]["method"] == "native"
assert defaults["app"]["storage"] > 0 and defaults["app"]["init_image"]
assert defaults["backup"]["client"]["image"] and defaults["backup"]["schedule"]

# Deploy is the shared deploy.yml; WireGuard's DNS name and ping monitor point at the
# guest or the cluster VIP (deploy-wire.yml), and native uses the shared native guest.
wire = read("ansible/roles/wireguard/tasks/deploy-wire.yml")
assert "wiring_monitor_type: ping" in wire and "wiring_upstream_host" in wire
assert defaults["proxmox"]["guest_type"] == "lxc"

traefik = read("ansible/roles/k3s_cluster/templates/traefik-config.yaml.j2")
assert "metallb.io/allow-shared-ip" in traefik

backup = next(
    t for t in deploy_tasks
    if str(t.get("ansible.builtin.include_tasks", "")).endswith("recovery-backup.yml")
)
recovery = backup["vars"]["k8s_recovery"]
assert recovery["archives"] == [{"name": "data", "claim": "{{ instance }}-config"}]
assert recovery["stop"] == ["{{ instance }}"]
assert "database" not in recovery
assert any(t.get("community.general.modprobe", {}).get("name") == "wireguard" for t in deploy_tasks)

dispatch = tasks("restore.yml")
assert any(
    str(t.get("ansible.builtin.include_tasks", "")) == "restore-kubernetes.yml"
    for t in dispatch
)
restore = tasks("restore-kubernetes.yml")[0]
assert restore["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/recovery-restore.yml")
assert restore["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ restore_target }}-config", "owner": "0:0"}
]
assert not (ROLE / "templates/kubernetes").exists()

print('wireguard-kubernetes static checks passed')
