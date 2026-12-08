#!/usr/bin/env python3
"""Check and apply an SMLIGHT SLZB coordinator against a fake HTTP API.

Checks: check mode reports each difference, including the installed and pinned firmware,
and sends no changing request; apply installs the pinned firmware and the declared radio
modes, and a second apply reports no change and sends no changing request; an address that
differs from the entry, static addressing and an address outside the entry's network are
refused before any change; a pin that is not a version is rejected; the login reaches the
API and never the output; the shared playbook runs the kind through its hooks and its own
login hook.

Guards against: a coordinator changed in check mode, and a firmware or radio switch repeated
on every run.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

ROLE = ROOT / "ansible/roles/network-slzb"
ENGINE = ROLE / "files/slzb.py"
sys.path.insert(0, str(ROOT / "gate"))
sys.path.insert(0, str(ROLE / "files"))
import fake_slzb  # noqa: E402
import slzb_model  # noqa: E402

failures = []
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "iot": {"cidr": "198.51.100.0/24", "vlan": 70}}
DEVICE = {"kind": "slzb", "managed": True, "address": "198.51.100.10", "network": "iot",
          "thread": True}
CHANGING = ("action=8", "action=16", "action=6", "cmd=3")
PASSWORD = "fake-slzb-password-material"


def check(condition, message):
    if not condition:
        failures.append(message)


def lab_state(**over):
    state = {"version": "v3.3.5.dev1", "ip": "127.0.0.1", "dhcp": True,
             "radios": [{"type": 0, "hw": "EFR32MG24", "version": 20251122},
                        {"type": 2, "hw": "CC2674P10", "version": 20260304}]}
    state.update(over)
    return state


def run(mode, state, device=None, login=None):
    fake = fake_slzb.Fake(state)
    port = fake.start()
    try:
        entry = {**(device or DEVICE), "address": "127.0.0.1", "http_port": port}
        networks = {**NETWORKS, "iot": {"cidr": "127.0.0.0/8", "vlan": 70}}
        env = {**os.environ, "SLZB_POLL_SECONDS": "0.05"}
        if login:
            env.update(SLZB_USER=login[0], SLZB_PASSWORD=login[1])
        proc = subprocess.run(
            [sys.executable, str(ENGINE), mode, "--catalog-url", f"http://127.0.0.1:{port}/catalog"],
            input=json.dumps({"name": "coordinator", "device": entry, "networks": networks,
                              "default_firmware": "v3.4.7"}),
            capture_output=True, text=True, timeout=60, env=env)
    finally:
        fake.stop()
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = {"unparsed": proc.stdout, "stderr": proc.stderr}
    return proc.returncode, result, state


def changing(state):
    return [p for p in state["log"] if any(c in p for c in CHANGING)]


# Check mode reports every difference, the two firmware versions, and changes nothing.
code, result, state = run("plan", lab_state(radios=[
    {"type": 0, "hw": "EFR32MG24", "version": 1}, {"type": 2, "hw": "CC2674P10", "version": 20260304}]))
check(code == 0 and result["status"] == "differs", f"plan: {code} {result}")
check("firmware: installed v3.3.5.dev1, pinned v3.4.7" in result["changes"], f"plan changes {result}")
check(any("radio 1" in c and "want otbr" in c for c in result["changes"]), f"plan radio {result}")
check("firmware: installed v3.3.5.dev1, pinned v3.4.7" in result["notes"], f"plan notes {result}")
check(not changing(state), f"check mode sent {changing(state)}")

# Apply installs the pinned firmware and the Thread radio mode; a second apply is a no-op.
code, result, state = run("apply", lab_state())
check(code == 0 and result["status"] == "applied", f"apply: {code} {result}")
check(state["version"] == "v3.4.7" and state["radios"][1]["type"] == 8,
      f"apply left {state['version']} {state['radios']}")
check(state["radios"][0]["type"] == 0, "apply changed the Zigbee radio")
again = {**state, "log": []}
code, result, state = run("apply", again)
check(code == 0 and result["status"] == "matches" and result["changes"] == [], f"second apply {result}")
check(not changing(state), f"second apply sent {changing(state)}")

# A Thread radio on older firmware, or another mode, is flashed from the catalog.
code, result, state = run("apply", lab_state(radios=[
    {"type": 0, "hw": "EFR32MG24", "version": 20251122},
    {"type": 1, "hw": "CC2674P10", "version": 20250101}], version="v3.4.7"))
check(code == 0 and state["radios"][1]["type"] == 8
      and any("action=6" in p for p in state["log"]), f"flash path: {code} {result}")

# Thread off leaves radio 1 alone; zigbee_mode router sets radio 0.
code, result, state = run("apply", lab_state(version="v3.4.7", radios=[
    {"type": 0, "hw": "EFR32MG24", "version": 1}, {"type": 8, "hw": "CC2674P10", "version": 20260304}]),
    {**DEVICE, "thread": False, "zigbee_mode": "router"})
check(code == 0 and state["radios"][0]["type"] == 1 and state["radios"][1]["type"] == 8,
      f"router mode: {code} {result} {state['radios']}")

# Refusals change nothing.
for label, state_over, device in (
        ("address", {"ip": "198.51.100.99"}, None),
        ("static", {"dhcp": False}, None)):
    code, result, state = run("apply", lab_state(**state_over), device)
    check(code == 3 and result["refused"] and not changing(state), f"{label}: {code} {result}")
code, result, state = run("apply", lab_state(), {**DEVICE, "firmware": "latest"})
check(code == 3 and "firmware" in result.get("error", "") and not state["log"], f"pin: {code} {result}")
try:
    slzb_model.compile_desired({**DEVICE, "address": "203.0.113.5"}, NETWORKS, "v3.4.7")
    check(False, "an address outside the network was accepted")
except slzb_model.ConfigError:
    pass
try:
    slzb_model.compile_desired({**DEVICE, "network": "nowhere"}, NETWORKS, "v3.4.7")
    check(False, "an unknown network was accepted")
except slzb_model.ConfigError:
    pass

# A login the coordinator asks for is sent, and never printed.
code, result, state = run("plan", lab_state(login="u:" + PASSWORD), login=("u", PASSWORD))
check(code == 0 and PASSWORD not in json.dumps(result), f"login: {code} {result}")
code, result, state = run("plan", lab_state(login="u:" + PASSWORD))
check(code == 2 and "401" in result.get("error", "") and PASSWORD not in json.dumps(result),
      f"missing login: {code} {result}")

# The shared playbook reaches the kind only through its hooks.
for hook in ("access", "reconcile", "bootstrap", "login"):
    check((ROLE / f"tasks/{hook}.yml").is_file(), f"network-slzb has no {hook} hook")
check("slzb" not in (ROOT / "ansible/playbooks/network/devices.yml").read_text().lower(),
      "the shared network playbook names a device kind")

import yaml  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
fake = fake_slzb.Fake(lab_state(login="admin:" + PASSWORD))
port = fake.start()
play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
play[0].pop("pre_tasks")
play[0]["vars"] = {
    "homelabinfra_config": {"networks": {**NETWORKS, "iot": {"cidr": "127.0.0.0/8"}},
                            "infrastructure": {"network_devices": {"coordinator": {
                                **DEVICE, "address": "127.0.0.1", "http_port": port}}}},
    "homelabinfra_infra": {"firewall": {"provider": "none"}},
    "homelabinfra_vault": {"network-devices": {"coordinator": {"username": "admin", "password": PASSWORD}}},
    "network_slzb_catalog_url": f"http://127.0.0.1:{port}/catalog",
}
playbook = ROOT / f"ansible/playbooks/network/.gate-slzb-{os.getpid()}.yml"
try:
    playbook.write_text(yaml.safe_dump(play))
    proc = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
             "SLZB_POLL_SECONDS": "0.05", "LAB_STATE_DIR": "/tmp/gate-slzb-state"})
finally:
    playbook.unlink(missing_ok=True)
    fake.stop()
output = proc.stdout + proc.stderr
check(proc.returncode == 0 and "firmware: installed v3.3.5.dev1, pinned v3.4.7" in output,
      f"playbook did not check the coordinator:\n{output[-3000:]}")
check(not changing(fake.state), "check mode changed the coordinator through the playbook")
check(PASSWORD not in output, "the login reached the playbook output")

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network slzb: ok")
