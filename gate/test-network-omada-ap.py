#!/usr/bin/env python3
"""Check and apply a standalone Omada EAP against a fake web interface.

Checks: check mode lists each difference and changes nothing; apply adds, changes and removes
SSIDs, each on its network's VLAN, reads back, and a second apply changes nothing; an entry
without ssids never reads or changes them; no request touches the AP's management VLAN or
address; a controller-managed AP is refused unchanged; mode controller does not even log in;
bad type, band, security, SSID name, a VLAN written in an SSID and a firmware without WPA3 are
refused; bootstrap sets a factory login, refuses a foreign one and keeps a login already set;
the access hook returns the web port and the shared playbook runs the type through its hooks;
no passphrase reaches the output.

Guards against: an AP change that locks the runner out or silently drops an SSID.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

ROLE = ROOT / "ansible/roles/network-omada"
sys.path.insert(0, str(ROOT / "gate"))
sys.path.insert(0, str(ROLE / "files"))
import fake_omada_ap  # noqa: E402

failures = []
OUTPUT = []
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "management": {"vlan": 10}, "iot": {"vlan": 30}, "guests": {"vlan": 40}}
PASS = {"Home": "home-passphrase-material", "Guest": "guest-passphrase-material"}
LOGIN = {"username": "homelab-infra", "password": "ap-login-password-material"}
DEVICE = {"kind": "omada", "type": "ap", "managed": True, "identity": "ap-wall",
          "ssids": {"Home": {"network": "iot"},
                    "Guest": {"network": "guests", "bands": ["2.4"], "hidden": True,
                              "security": "wpa2"}}}


def check(condition, message):
    if not condition:
        failures.append(message)


def ap_state(**over):
    state = {"login": dict(LOGIN), "device_name": "EAP615-Wall", "ssids": {}}
    state.update(over)
    return state


def run(mode, state, device=None, passphrases=PASS, script="omada_ap.py", payload=None, env=None):
    fake = fake_omada_ap.Fake(state)
    port = fake.start()
    try:
        entry = {**(device or DEVICE), "address": "127.0.0.1", "http_port": port}
        body = payload(entry) if payload else {"name": "ap", "device": entry,
                                               "networks": NETWORKS, "passphrases": passphrases}
        proc = subprocess.run(
            [sys.executable, str(ROLE / "files" / script), mode], input=json.dumps(body),
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "OMADA_USER": LOGIN["username"],
                 "OMADA_PASSWORD": LOGIN["password"], **(env or {})})
    finally:
        fake.stop()
    OUTPUT.append(proc.stdout + proc.stderr)
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = {"unparsed": proc.stdout, "stderr": proc.stderr}
    return proc.returncode, result


def text(result):
    return json.dumps(result)


# Check mode lists every difference and changes nothing.
state = ap_state(ssids={"Old": {"vlan": 5, "hidden": False, "bands": ["2.4"],
                                "security": "wpa2", "psk": "x"}})
code, result = run("plan", state)
joined = text(result)
check(code == 0 and result["status"] == "differs", f"plan: {code} {result}")
for want in ("identity", "ssid Home: add on VLAN 30", "ssid Guest: add on VLAN 40", "ssid Old: remove"):
    check(want in joined, f"plan lacks {want!r}: {joined}")
check(state["writes"] == [], f"check mode wrote: {state['writes']}")

# Apply: each SSID lands on its network's VLAN; the management VLAN and address are untouched.
code, result = run("apply", state)
check(code == 0 and result["status"] == "applied", f"apply: {code} {result}")
check(state["ssids"]["Home"]["vlan"] == 30 and state["ssids"]["Guest"]["vlan"] == 40
      and set(state["ssids"]) == {"Home", "Guest"}, f"ssids after apply: {state['ssids']}")
check(state["ssids"]["Home"]["bands"] == ["2.4", "5"] and state["ssids"]["Home"]["security"] == "wpa2-wpa3"
      and state["ssids"]["Guest"]["hidden"] is True, "SSID defaults not applied")
check(state["device_name"] == "ap-wall", "identity not applied")
check(all(w.split()[1] in ("device_info", "wlan") for w in state["writes"])
      and state["mgmt"] == {"vlan": 10, "address": "192.0.2.50"},
      f"a write reached more than the name and SSIDs: {state['writes']} {state['mgmt']}")

# A second apply changes nothing.
state["writes"].clear()
code, result = run("apply", state)
check(code == 0 and result["status"] == "matches" and not state["writes"], f"repeat: {code} {result}")

# Removing an SSID from the entry removes it from the AP.
less = {**DEVICE, "ssids": {"Home": DEVICE["ssids"]["Home"]}}
code, result = run("apply", state, device=less)
check(code == 0 and set(state["ssids"]) == {"Home"}, f"removal: {code} {result} {state['ssids']}")

# An entry without ssids never reads or changes them.
bare = {k: v for k, v in DEVICE.items() if k != "ssids"}
state = ap_state(ssids={"Keep": {"vlan": 5, "hidden": False, "bands": ["5"], "security": "wpa2", "psk": "p"}})
code, result = run("apply", state, device=bare)
check(code == 0 and set(state["ssids"]) == {"Keep"} and not any("wlan" in w for w in state["writes"]),
      f"no ssids key: {code} {result} {state}")
check(not state.get("wlan_reads"), "an entry without ssids read the AP's SSIDs")

# A missing passphrase is reported in check and refused in apply.
state = ap_state()
code, result = run("plan", state, passphrases={})
check(code == 0 and "generate and store" in text(result), f"missing passphrase plan: {result}")
code, result = run("apply", state, passphrases={})
check(code == 3 and not state["writes"], f"missing passphrase apply: {code} {result}")

# A controller-managed AP is refused and nothing changes; mode controller does not log in.
state = ap_state(controller="Omada Controller")
code, result = run("apply", state)
check(code == 3 and "forget" in result.get("error", "") and "factory" in result["error"]
      and not state["writes"], f"controller-managed: {code} {result}")
state = ap_state()
code, result = run("apply", state, device={**DEVICE, "mode": "controller"})
check(code == 0 and state["requests"] == [] and "neither read nor changed" in text(result),
      f"mode controller: {code} {result} {state['requests']}")

# Refusals, each naming the value and changing nothing.
def refuse(label, ssids, needle, **over):
    state = ap_state(**over)
    code, result = run("apply", state, device={**DEVICE, "ssids": ssids})
    check(code == 3 and needle in result.get("error", "") and not state["writes"],
          f"{label}: {code} {result}")


refuse("band", {"Home": {"network": "iot", "bands": ["6"]}}, "does not have")
refuse("security", {"Home": {"network": "iot", "security": "wep"}}, "wep")
refuse("empty name", {"": {"network": "iot"}}, "SSID ''")
refuse("long name", {"x" * 33: {"network": "iot"}}, "32 bytes")
refuse("vlan in ssid", {"Home": {"network": "iot", "vlan": 30}}, "vlan")
refuse("no wpa3", {"Home": {"network": "iot"}}, "lacks WPA3", wpa3=False)
refuse("network", {"Home": {"network": "nowhere"}}, "nowhere")

# Bootstrap: factory login becomes the seed login; a foreign login is refused unchanged.
def boot(state):
    return run("bootstrap", state, script="omada_ap.py",
               payload=lambda e: {"device": e, "login": LOGIN})


state = {"login": {"username": "admin", "password": "admin"}}
code, result = boot(state)
check(code == 0 and state["login"] == LOGIN and result["status"] == "applied", f"bootstrap: {code} {result}")
code, result = boot(state)
check(code == 0 and result["status"] == "matches" and len(state["writes"]) == 1, f"bootstrap again: {result}")
state = {"login": {"username": "admin", "password": "someone-elses"}}
code, result = boot(state)
check(code == 3 and state["login"]["password"] == "someone-elses" and not state["writes"],
      f"bootstrap foreign: {code} {result}")

# No secret reaches any output.
check(not any(secret in out for out in OUTPUT
              for secret in list(PASS.values()) + [LOGIN["password"]]), "a secret reached the output")

# The hooks, and the shared playbook running an AP and a switch's login choice.
for hook in ("access", "reconcile", "bootstrap", "login"):
    check((ROLE / f"tasks/{hook}.yml").is_file(), f"network-omada has no {hook} hook")

import yaml  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
state = ap_state(ssids={"Home": {"vlan": 30, "hidden": False, "bands": ["2.4", "5"],
                                 "security": "wpa2-wpa3", "psk": PASS["Home"]}})
fake = fake_omada_ap.Fake(state)
port = fake.start()
play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
play[0].pop("pre_tasks")
play[0]["vars"] = {
    "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {"ap": {
        **{**DEVICE, "ssids": {"Home": DEVICE["ssids"]["Home"]}},
        "address": "127.0.0.1", "http_port": port}}}},
    "homelabinfra_infra": {"firewall": {"provider": "none"}},
    "homelabinfra_vault": {"network-devices": {"ap": {**LOGIN, "ssid/Home": PASS["Home"]}}},
}
playbook = ROOT / f"ansible/playbooks/network/.gate-omada-ap-{os.getpid()}.yml"
try:
    playbook.write_text(yaml.safe_dump(play))
    proc = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
             "LAB_STATE_DIR": "/tmp/gate-omada-ap-state"})
finally:
    playbook.unlink(missing_ok=True)
    fake.stop()
output = proc.stdout + proc.stderr
check(proc.returncode == 0 and "identity" in output and not state["writes"],
      f"playbook did not check the AP:\n{output[-3000:]}")
check(not any(s in output for s in list(PASS.values()) + [LOGIN["password"]]),
      "a secret reached the playbook output")

# prepare.yml seeds an AP's username and password (no key), keeps them, and bootstrap-device.yml
# sets a factory AP's login from the seed and refuses a foreign one.
import shutil  # noqa: E402
import tempfile  # noqa: E402

tmp = tempfile.TemporaryDirectory(prefix="hli-omada-ap-")
root = Path(tmp.name)
(root / "ansible/playbooks/network").mkdir(parents=True)
for name in ("vars", "tasks", "roles"):
    (root / "ansible" / name).symlink_to(ROOT / "ansible" / name)
for name in ("prepare.yml", "bootstrap-device.yml"):
    shutil.copy(ROOT / "ansible/playbooks/network" / name, root / "ansible/playbooks/network")
(root / "config").mkdir()
(root / "config/proxmox.yml").write_text(yaml.safe_dump({"networks": NETWORKS}))
(root / "config/infrastructure.yml").write_text(yaml.safe_dump({"firewall": {"provider": "none"},
    "network_devices": {"ap": {**DEVICE, "address": "192.0.2.51"}}}))
seed = root / "config/seed/secrets.json"


def play(name, *args):
    proc = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", f"playbooks/network/{name}", *args],
        cwd=root / "ansible", capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL,
        env={k: v for k, v in {**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg")}.items()
             if k not in ("HOMELABINFRA_VAULT_FILE", "LAB_STATE_DIR")})
    return proc.returncode, proc.stdout + proc.stderr


code, output = play("prepare.yml")
login = json.loads(seed.read_text())["network-devices"]["ap"] if code == 0 else {}
check(code == 0 and set(login) == {"username", "password"} and login["username"] == "homelab-infra"
      and len(login["password"]) == 32 and login["password"] not in output, f"AP prepare: {code} {login}")
before = seed.read_bytes()
code, output = play("prepare.yml")
check(code == 0 and seed.read_bytes() == before, "AP prepare rerun changed the seed file")

state = {"login": {"username": "admin", "password": "admin"}}
fake = fake_omada_ap.Fake(state)
port = fake.start()
args = ["-e", "device=ap", "-e", "kind=omada", "-e", "type=ap", "-e", "bootstrap_host=127.0.0.1",
        "-e", f"bootstrap_port={port}"]
code, output = play("bootstrap-device.yml", *args)
check(code == 0 and state["login"] == login and login["password"] not in output,
      f"AP bootstrap: {code}\n{output[-1500:]}")
code, output = play("bootstrap-device.yml", *args)
check(code == 0 and len(state["writes"]) == 1, f"AP bootstrap rerun: {code} {state['writes']}")
state["login"] = {"username": "admin", "password": "someone-elses"}
state["writes"].clear()
code, output = play("bootstrap-device.yml", *args)
check(code != 0 and not state["writes"] and state["login"]["password"] == "someone-elses"
      and "neither the factory default" in output, f"AP bootstrap foreign: {code}\n{output[-1500:]}")
fake.stop()
tmp.cleanup()

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network omada ap: ok")
