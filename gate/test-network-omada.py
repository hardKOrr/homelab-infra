#!/usr/bin/env python3
"""Check and apply a standalone Omada switch against a fake CLI session.

Lab #1209: EOF without CLI logout could exhaust switch sessions and hang SSH;
every accepted connection must exit both EXEC levels before transport shutdown.

Checks: check mode reports each difference and changes nothing; apply changes the running
configuration, confirms a fresh login, reads the switch again and only then saves the
startup configuration; a lost login leaves the startup configuration unsaved; a withheld
confirmation does too; a second apply reports no change and saves nothing; a change to the
management VLAN on a port is refused before any change; VLAN IDs come only from networks:;
mode controller changes nothing and does not log in; an unmanaged device is not contacted;
a changed host key stops the run; no secret reaches the output; the shared playbook runs
the kind through its hooks.

Guards against: a switch change saved before the runner proved it still reaches the switch.
"""

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

ROLE = ROOT / "ansible/roles/network-omada"
ENGINE = ROLE / "files/omada.py"
FAKE = ROOT / "gate/fake_omada.py"
SECRET_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake-private-key-material\n-----END OPENSSH PRIVATE KEY-----"
failures = []

NETWORKS = {
    "default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
    "management": {"vlan": 99},
    "iot": {"vlan": 30},
    "servers": {"vlan": 20},
}
P1, P2, P3, UP = ("two-gigabitEthernet 1/0/1", "two-gigabitEthernet 1/0/2",
                  "two-gigabitEthernet 1/0/3", "ten-gigabitEthernet 1/0/9")

DEVICE = {
    "kind": "omada", "address": "192.0.2.13", "managed": True, "confirm_seconds": 2,
    "identity": "sw-poe-13",
    "ntp_client": {"timezone": "UTC-06:00", "servers": ["192.0.2.1", "192.0.2.2"], "interval_hours": 11},
    "management": {"network": "management"},
    "ports": {
        UP: {"tagged": ["management", "servers", "iot"], "pvid": "management"},
        P1: {"untagged": ["iot"], "pvid": "iot", "poe": True},
        P2: {"tagged": ["management"], "untagged": ["servers"], "pvid": "servers",
             "poe": False},
    },
}


def running_with_management():
    """The switch as the runner finds it: management already on VLAN 99 through the uplink."""
    cfg = {"hostname": "TL-SG2210XMP-M2", "ntp": None, "vlans": [1, 99], "gateway": "192.0.2.1",
           "mgmt": {"vlan": 99, "address": "192.0.2.13", "mask": "255.255.255.0"},
           "ports": {}}
    from importlib import import_module
    fake = import_module("fake_omada")
    cfg["ports"] = {p: {"member": {"1": "untagged"}, "pvid": 1, "poe": True}
                    for p in fake.PORTS}
    cfg["ports"][UP]["member"] = {"99": "tagged", "1": "untagged"}
    cfg["ports"][UP]["pvid"] = 99
    return cfg


sys.path.insert(0, str(FAKE.parent))


def check(condition, message):
    if not condition:
        failures.append(message)


class Lab:
    def __init__(self, host_key="ssh-rsa AAAAfakekeyone"):
        self.dir = tempfile.TemporaryDirectory(prefix="hli-omada-test-")
        self.state_file = Path(self.dir.name) / "fake.json"
        self.state_dir = Path(self.dir.name) / "state"
        cfg = running_with_management()
        self.save({"host_key": host_key, "running": cfg,
                   "startup": copy.deepcopy(cfg), "log": []})

    def save(self, state):
        self.state_file.write_text(json.dumps(state))

    def state(self):
        return json.loads(self.state_file.read_text())

    def run(self, mode, device=None, *extra):
        payload = {"name": "sw-poe-13", "device": device or DEVICE, "networks": NETWORKS}
        env = {**os.environ, "FAKE_OMADA_STATE": str(self.state_file),
               "OMADA_SSH_KEY": SECRET_KEY.replace("\n", "\r\n")}  # as Vaultwarden returns it
        proc = subprocess.run(
            [sys.executable, str(ENGINE), mode, "--state-dir", str(self.state_dir),
             "--runner-address", "203.0.113.10", "--ssh", str(FAKE), *extra],
            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=120)
        check(not self.state().get("unclean_disconnects"),
              f"{mode}: SSH disconnected without exiting the CLI")
        check("fake-private-key-material" not in proc.stdout + proc.stderr,
              f"{mode}: the key reached the output")
        return proc.returncode, json.loads(proc.stdout)

    def commands(self):
        return [c for _, c in self.state()["log"]]


def config_commands(commands):
    return [c for c in commands if c.startswith(("hostname", "system-time", "vlan ", "ip ",
                                                 "switchport", "no switchport", "power"))]


# Check mode reports every difference and changes nothing.
lab = Lab()
code, result = lab.run("plan")
check(code == 0 and result["status"] == "differs", f"plan: {code} {result}")
expected = {
    "identity: set name TL-SG2210XMP-M2 -> sw-poe-13",
    f"port {P2}: set poe enabled -> disabled",
    f"port {P1}: set pvid 1 -> 30",
    f"port {P1}: remove VLAN 1 (untagged)",
    f"port {UP}: remove VLAN 1 (untagged)",
}
check(expected <= set(result["changes"]), f"plan changes: {result['changes']}")
check("vlan 30: create" in result["changes"], f"plan misses VLAN 30: {result['changes']}")
check(not result["refused"], f"plan refused: {result['refused']}")
check(not config_commands(lab.commands()), f"plan changed the switch: {lab.commands()}")
check(lab.state().get("logouts") == 1, "plan did not release its switch CLI session")
check(lab.state().get("saved", 0) == 0, "plan saved the configuration")

# Apply: running first, then a fresh login and a re-read, then the save.
lab = Lab()
code, result = lab.run("apply")
check(code == 0 and result["status"] == "applied", f"apply: {code} {result}")
log = lab.state()["log"]
last_change = max(i for i, (_, c) in enumerate(log) if c in config_commands(lab.commands()))
save_at = next(i for i, (_, c) in enumerate(log) if c == "copy running-config startup-config")
check(last_change < save_at, "the startup configuration was saved before the last change")
check(log[save_at][0] > log[last_change][0], "the save came from the session that made the change")
reread = [i for i, (conn, c) in enumerate(log)
          if conn == log[save_at][0] and c == "show running-config" and i < save_at]
check(reread, "the switch was not read again before the save")
state = lab.state()
check(state["running"]["hostname"] == "sw-poe-13", "identity not applied")
check(state["running"]["ports"][P2]["poe"] is False, "PoE not applied")
check(state["running"]["ports"][P2]["member"] == {"99": "tagged", "20": "untagged"},
      f"VLAN membership not exact: {state['running']['ports'][P2]['member']}")
check("1" not in state["running"]["ports"][P1]["member"], "VLAN 1 not removed from a port")
check(state["running"]["ports"][P3]["member"] == {"1": "untagged"}, "an undeclared port changed")
check(state["startup"] == state["running"], "startup configuration not saved")
check((lab.state_dir / "known_hosts").read_text() == "hli-sw-poe-13 ssh-rsa AAAAfakekeyone\n",
      "host key not recorded on first contact")

# A second apply reports no change, changes nothing and saves nothing.
before = len(lab.state()["log"])
saved = lab.state()["saved"]
code, result = lab.run("apply")
again = [c for _, c in lab.state()["log"][before:]]
check(code == 0 and result["status"] == "unchanged" and not result["changes"],
      f"second apply: {code} {result}")
check(not config_commands(again) and lab.state()["saved"] == saved,
      f"second apply changed or saved: {again}")

# Without a login after the change, nothing is saved.
lab = Lab()
state = lab.state()
state["cut_after_change"] = True
lab.save(state)
code, result = lab.run("apply")
check(code == 2 and "unsaved" in result.get("error", ""), f"lost reach: {code} {result}")
check(lab.state().get("saved", 0) == 0 and lab.state()["startup"] == running_with_management(),
      "the startup configuration changed although reach was never confirmed")
check(lab.state()["running"]["hostname"] == "sw-poe-13", "the lost-reach run changed nothing")

# A withheld confirmation applies but saves nothing; the next apply saves what is left.
lab = Lab()
code, result = lab.run("apply", None, "--withhold-confirmation")
check(code == 0 and result["status"] == "confirmation withheld", f"withheld: {result}")
check(lab.state().get("saved", 0) == 0, "a withheld confirmation saved the configuration")
code, result = lab.run("apply", None, "--withhold-confirmation")
check(code == 0 and result["status"] == "confirmation withheld"
      and lab.state().get("saved", 0) == 0, f"second withheld apply saved: {code} {result}")
code, result = lab.run("plan")
check(result["changes"] == ["startup configuration: unsaved changes"],
      f"plan after a withheld apply: {result}")
code, result = lab.run("apply")
check(code == 0 and result["status"] == "applied" and lab.state()["saved"] == 1,
      f"apply after a withheld apply: {code} {result}")

# A pager in the switch's output is answered.
lab = Lab()
state = lab.state()
state["pager"] = True
lab.save(state)
code, result = lab.run("plan")
check(code == 0 and result["status"] == "differs", f"pager: {code} {result}")

# The management VLAN cannot leave or be retagged on a port that carries it.
for name, edit in {
    "removed from the uplink": lambda d: d["ports"].update({UP: {"tagged": ["servers"]}}),
    "retagged on the uplink": lambda d: d["ports"].update(
        {UP: {"untagged": ["management"], "tagged": ["servers"]}}),
    "management PVID moved on a port that tags it": lambda d: d["ports"].update(
        {UP: {"tagged": ["management"], "pvid": "servers"}}),
    "management address": lambda d: d.update(address="192.0.2.14"),
}.items():
    lab = Lab()
    device = copy.deepcopy(DEVICE)
    edit(device)
    code, result = lab.run("apply", device)
    check(code == 3 and result["refused"], f"{name} was not refused: {code} {result}")
    check(not config_commands(lab.commands()), f"refused {name} change touched the switch")
    check(lab.state().get("saved", 0) == 0, f"refused {name} saved")

# VLAN IDs come only from networks:.
for name, edit in {
    "numeric pvid": lambda d: d["ports"].update({P1: {"pvid": 20}}),
    "unknown network": lambda d: d["ports"].update({P1: {"tagged": ["storage"]}}),
    "bad port name": lambda d: d["ports"].update({"port 1": {}}),
    "unknown key": lambda d: d.update(snmp={}),
}.items():
    lab = Lab()
    device = copy.deepcopy(DEVICE)
    edit(device)
    code, result = lab.run("plan", device)
    check(code == 3 and "error" in result, f"{name} was accepted: {code} {result}")

# Mode controller changes nothing and does not log in; standalone is the default.
lab = Lab()
for mode in ("plan", "apply"):
    code, result = lab.run(mode, {**DEVICE, "mode": "controller"})
    check(code == 0 and result["status"] == "controller", f"controller {mode}: {code} {result}")
check(lab.state().get("connections", 0) == 0, "a controller-mode switch was contacted")
code, result = lab.run("plan", {**DEVICE, "mode": "bogus"})
check(code == 3, f"unknown mode accepted: {result}")

# An unmanaged device is not contacted.
lab = Lab()
code, result = lab.run("apply", {k: v for k, v in DEVICE.items() if k != "managed"})
check(code == 3 and lab.state().get("connections", 0) == 0, f"unmanaged: {code} {result}")

# A changed host key stops the run before anything is sent.
lab = Lab()
lab.run("plan")
state = lab.state()
state["host_key"] = "ssh-rsa AAAAimpostor"
lab.save(state)
before = len(state["log"])
code, result = lab.run("plan")
check(code == 3 and "host key" in result.get("error", ""), f"changed key accepted: {result}")
check(len(lab.state()["log"]) == before, "commands ran on a host with a changed key")

# The shared playbook reaches the kind only through its hooks.
for hook in ("access", "reconcile", "bootstrap"):
    check((ROLE / f"tasks/{hook}.yml").is_file(), f"network-omada has no {hook} hook")
check("omada" not in (ROOT / "ansible/playbooks/network/devices.yml").read_text().lower(),
      "the shared network playbook names a device kind")

# The shared playbook, run as a job would: check mode through the role's reconcile hook.
import yaml  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
lab = Lab()
play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
play[0].pop("pre_tasks")
login = {"username": "admin", "ssh_private_key": SECRET_KEY + "\n",
         "ssh_public_key": "ssh-rsa AAAAfakepublic", "backup_password": "unused",
         "password": "device-admin-test-password"}
play[0]["vars"] = {
    "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {
        "sw-poe-13": DEVICE}}},
    "homelabinfra_infra": {"firewall": {"provider": "none"}},
    "homelabinfra_vault": {"network-devices": {"sw-poe-13": login}},
    "network_device_ssh": str(FAKE),
}
playbook = ROOT / f"ansible/playbooks/network/.gate-omada-{os.getpid()}.yml"
try:
    playbook.write_text(yaml.safe_dump(play))
    proc = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
             "FAKE_OMADA_STATE": str(lab.state_file), "LAB_STATE_DIR": str(lab.state_dir)})
finally:
    playbook.unlink(missing_ok=True)
output = proc.stdout + proc.stderr
check(proc.returncode == 0 and "identity: set name TL-SG2210XMP-M2 -> sw-poe-13" in output,
      f"playbook did not check the switch:\n{output[-3000:]}")
check(not config_commands(lab.commands()), "check mode changed the switch through the playbook")
check("fake-private-key-material" not in output, "the key reached the playbook output")

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network omada: ok")
