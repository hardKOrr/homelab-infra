#!/usr/bin/env python3
"""Proof for #1064, a Ruckus Unleashed AP applied from a workstation (bring_up=true).

Checks, through playbooks/network/devices.yml against gate/fake_ruckus.py with no Vaultwarden
session:
  - an apply whose SSID has no seeded passphrase stops naming that SSID, generates and stores
    nothing, and leaves the AP unchanged;
  - with `ssid/<name>` in the seed the apply adds the SSID with the ownership marker on its
    network's VLAN, a second apply reports no change, and no secret reaches the output.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

sys.path.insert(0, str(ROOT / "gate"))
import yaml  # noqa: E402

import fake_ruckus  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
LOGIN = {"username": "admin", "password": "bring-up-login-material"}
PHRASE = "bring-up-passphrase-material"
NETWORKS = {"default": {"cidr": "192.0.2.0/24"}, "iot": {"vlan": 30}}
CONFIG_DIR = tempfile.mkdtemp(prefix="proof-ruckus-config-")
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


def apply(state, seed):
    fake = fake_ruckus.Fake(state)
    port = fake.start()
    play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
    play[0].pop("pre_tasks")
    play[0]["vars"] = {
        "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {"ap": {
            "kind": "ruckus", "managed": True, "ssids": {"Home": {"network": "iot"}},
            "address": "127.0.0.1", "https_port": port}}}},
        "homelabinfra_infra": {"firewall": {"provider": "none"}},
        "homelabinfra_vault": {"network-devices": {"ap": {**LOGIN, **seed}}},
        # load-user-vars.yml sets this; a bring-up run keeps its state under <config>/seed.
        "_luv_config_dir": CONFIG_DIR,
    }
    playbook = ROOT / f"ansible/playbooks/network/.proof-ruckus-{os.getpid()}.yml"
    try:
        playbook.write_text(yaml.safe_dump(play))
        proc = subprocess.run(
            [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook),
             "-e", "mode=apply", "-e", "bring_up=true"],
            capture_output=True, text=True, timeout=300,
            env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
                 "LAB_STATE_DIR": tempfile.mkdtemp(prefix="proof-ruckus-")})
    finally:
        playbook.unlink(missing_ok=True)
        fake.stop()
    return proc.returncode, proc.stdout + proc.stderr


state = {"login": dict(LOGIN), "wlans": []}
code, output = apply(state, {})
check(code != 0 and "ssid Home has no passphrase" in output and "Bitwarden" not in output
      and not state["writes"] and not state["wlans"],
      f"bring-up without a seeded passphrase:\n{output[-2500:]}")

code, output = apply(state, {"ssid/Home": PHRASE})
home = next((w for w in state["wlans"] if w["attrs"]["name"] == "Home"), None)
check(code == 0 and home is not None and home["attrs"]["vlan-id"] == "30"
      and home["attrs"]["description"] == "Owned by homelab-infra"
      and home["wpa"]["passphrase"] == PHRASE, f"bring-up apply:\n{output[-2500:]}")
check(PHRASE not in output and LOGIN["password"] not in output, "a secret reached the output")

state["writes"].clear()
code, output = apply(state, {"ssid/Home": PHRASE})
check(code == 0 and "status: matches" in output and not state["writes"],
      f"bring-up repeat:\n{output[-2500:]}")

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("ruckus bring-up proof: ok")
