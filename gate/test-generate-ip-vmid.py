#!/usr/bin/env python3
"""generate-ip.yml never hands out the address an existing guest's VMID encodes.

An ISO appliance such as PBS sets its own address, so its Proxmox config shows none and
the inventory has no ansible_host for it. Its VMID still encodes the address, and giving
that address to a new guest derives the same VMID.

Guards against: a new guest given the address an existing guest's VMID already encodes,
or an address inside its network's own dhcp.range; and `dhcp` inherited from networks.default.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml


ROOT = Path(__file__).resolve().parent.parent
GENERATE_IP = ROOT / "ansible/tasks/network/generate-ip.yml"
ANSIBLE_PLAYBOOK = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")


DEFAULT_NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1", "ip_offset": 10}}


def allocate(clients, expected, networks=None, network_name=""):
    assert ANSIBLE_PLAYBOOK, "ansible-playbook executable is not configured"
    with tempfile.TemporaryDirectory(prefix="homelab-generate-ip.") as directory:
        root = Path(directory)
        # generate-ip.yml runs {{ playbook_dir }}/../../scripts/allocate-ip.py
        (root / "scripts").symlink_to(ROOT / "ansible/scripts")
        play_dir = root / "playbooks/apps"
        play_dir.mkdir(parents=True)
        inventory = {
            "all": {
                "vars": {"homelabinfra_proxmox_inventory_complete": True},
                "hosts": {"localhost": {"ansible_connection": "local"}},
                "children": {"proxmox_clients": {"hosts": clients}},
            }
        }
        (root / "inventory.yml").write_text(yaml.safe_dump(inventory), encoding="utf-8")
        (play_dir / "allocate.yml").write_text(yaml.safe_dump([{
            "hosts": "localhost",
            "gather_facts": False,
            "vars": {"homelabinfra_config": {"networks": networks or DEFAULT_NETWORKS},
                     "network_name": network_name},
            "tasks": [
                {"ansible.builtin.import_tasks": str(GENERATE_IP)},
                {"ansible.builtin.assert": {"that": [f"final_ip_address == {expected!r}"]}},
            ],
        }]), encoding="utf-8")
        result = subprocess.run(
            [ANSIBLE_PLAYBOOK, "-i", str(root / "inventory.yml"), str(play_dir / "allocate.yml")],
            env=os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"},
            text=True, capture_output=True, check=False,
        )
        assert result.returncode == 0, f"expected {expected}\n{result.stdout}{result.stderr}"


def main():
    seen = {"proxmox_node": "pve-a", "proxmox_vmid": 192002010, "ansible_host": "192.0.2.10"}
    # PBS-like: no address in its config, VMID encodes 192.0.2.11
    appliance = {"proxmox_node": "pve-a", "proxmox_vmid": 192002011, "ansible_host": ""}
    # A VMID outside this network's encoding reserves nothing here.
    foreign = {"proxmox_node": "pve-a", "proxmox_vmid": 100, "ansible_host": ""}
    allocate({"seen": seen}, "192.0.2.11")
    allocate({"seen": seen, "pbs": appliance, "other": foreign}, "192.0.2.12")
    # A network's own dhcp.range is never allocated; a band that inherits `default`
    # does not inherit default's range.
    with_dhcp = {"default": {**DEFAULT_NETWORKS["default"], "dhcp": {"range": "192.0.2.10-192.0.2.19"}},
                 "band": {"ip_offset": 10}}
    allocate({}, "192.0.2.20", with_dhcp)
    allocate({}, "192.0.2.10", with_dhcp, "band")
    print("generate-ip: addresses encoded in existing VMIDs and DHCP ranges are never "
          "reallocated, and dhcp is never inherited")


if __name__ == "__main__":
    main()
