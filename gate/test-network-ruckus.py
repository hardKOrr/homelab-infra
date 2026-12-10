#!/usr/bin/env python3
"""Check and apply a Ruckus Unleashed AP against a fake Unleashed web interface.

Checks: check mode lists each difference (an SSID to add, change or remove) and changes
nothing; apply adds each declared SSID with the ownership marker in its description, on its
network's VLAN, with its security, hidden flag and passphrase, removes an owned SSID the entry
no longer lists, and leaves every unowned SSID as it was; before the first change it saves the
WLAN list, without passphrases, under the state directory and never overwrites that file; a
second apply changes nothing; removing an SSID from the entry removes only that SSID; an entry
that declares the name of an unowned SSID is refused before any change and names it; an
untested firmware is refused by apply before any change and reported by check; the HTTPS
certificate is pinned on first contact and a different one stops the run before the login;
an entry without ssids reads and changes no WLAN; bad security, unknown keys and a VLAN written
in an SSID are refused; only WLAN requests write; the hooks exist, and the shared playbook runs
the kind through them; no passphrase or login reaches the output.

Guards against: an AP change that overwrites an SSID homelab-infra does not own, or that runs
against firmware whose interface was never checked.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

ROLE = ROOT / "ansible/roles/network-ruckus"
sys.path.insert(0, str(ROOT / "gate"))
sys.path.insert(0, str(ROLE / "files"))
import fake_ruckus  # noqa: E402
import ruckus_model  # noqa: E402
from fake_ruckus import wlan  # noqa: E402

failures = []
OUTPUT = []
OWNER = ruckus_model.OWNER
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "management": {"vlan": 10}, "iot": {"vlan": 30}, "guests": {"vlan": 40}}
PASS = {"Home": "home-passphrase-material", "Guest": "guest-passphrase-material"}
LOGIN = {"username": "admin", "password": "ruckus-login-password-material"}
NEIGHBOUR_PASS = "neighbour-passphrase-material"
DEVICE = {"kind": "ruckus", "managed": True,
          "ssids": {"Home": {"network": "iot"},
                    "Guest": {"network": "guests", "hidden": True, "security": "wpa2"}}}
TESTED = ["200.19.7.11"]
PYTHON = Path.home() / ".venvs/homelab-ansible/bin/python"


def check(condition, message):
    if not condition:
        failures.append(message)


def ap_state(**over):
    state = {"login": dict(LOGIN),
             "wlans": [wlan("Neighbour", vlan=1, passphrase=NEIGHBOUR_PASS, wid=1),
                       wlan("Stale", vlan=30, description=OWNER, encryption="wpa23-mixed",
                            passphrase="stale-passphrase-material", wid=2)]}
    state.update(over)
    return state


def run(mode, state, device=None, passphrases=PASS, tested=TESTED, state_dir=None):
    fake = fake_ruckus.Fake(state)
    port = fake.start()
    state_dir = state_dir or tempfile.mkdtemp(prefix="hli-ruckus-state-")
    try:
        entry = {**(device or DEVICE), "address": "127.0.0.1", "https_port": port}
        body = {"name": "ap", "device": entry, "networks": NETWORKS,
                "passphrases": passphrases, "tested_firmware": tested}
        proc = subprocess.run(
            [str(PYTHON), str(ROLE / "files/ruckus_ap.py"), mode, "--state-dir", state_dir],
            input=json.dumps(body), capture_output=True, text=True, timeout=120,
            env={**os.environ, "RUCKUS_USER": LOGIN["username"],
                 "RUCKUS_PASSWORD": LOGIN["password"], "RUCKUS_TIMEOUT": "10"})
    finally:
        fake.stop()
    OUTPUT.append(proc.stdout + proc.stderr)
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = {"unparsed": proc.stdout, "stderr": proc.stderr[-2000:]}
    return proc.returncode, result


def by_name(state, name):
    return next((w for w in state["wlans"] if w["attrs"]["name"] == name), None)


def text(result):
    return json.dumps(result)


# Check mode lists every difference, reports the firmware, and changes nothing.
state = ap_state()
code, result = run("plan", state)
joined = text(result)
check(code == 0 and result.get("status") == "differs" and result.get("firmware", "").startswith("200.19.7.11"),
      f"plan: {code} {result}")
for want in ("ssid Home: add on VLAN 30", "ssid Guest: add on VLAN 40", "ssid Stale: remove"):
    check(want in joined, f"plan lacks {want!r}: {joined}")
check("Neighbour" not in joined, f"plan lists an unowned SSID: {joined}")
check(state["writes"] == [], f"check mode wrote: {state['writes']}")

# Apply: each declared SSID lands with the marker, its VLAN, security, hidden flag and
# passphrase; the owned SSID the entry dropped goes; the unowned one is untouched; the WLAN
# list is saved first, without passphrases.
state = ap_state()
neighbour_before = json.dumps(by_name(state, "Neighbour"), sort_keys=True)
state_dir = tempfile.mkdtemp(prefix="hli-ruckus-state-")
code, result = run("apply", state, state_dir=state_dir)
check(code == 0 and result.get("status") == "applied", f"apply: {code} {result}")
home, guest = by_name(state, "Home"), by_name(state, "Guest")
check(home is not None and guest is not None and by_name(state, "Stale") is None,
      f"ssids after apply: {[w['attrs']['name'] for w in state['wlans']]}")
if home and guest:
    check(home["attrs"]["description"] == OWNER and guest["attrs"]["description"] == OWNER,
          "a created SSID lacks the ownership marker")
    check(home["attrs"]["vlan-id"] == "30" and guest["attrs"]["vlan-id"] == "40",
          "an SSID is not on its network's VLAN")
    check(home["attrs"]["encryption"] == "wpa23-mixed" and guest["attrs"]["encryption"] == "wpa2",
          "security not applied")
    check(home["attrs"]["close-system"] == "false" and guest["attrs"]["close-system"] == "true",
          "hidden not applied")
    check(home["wpa"]["passphrase"] == PASS["Home"] and home["wpa"]["sae-passphrase"] == PASS["Home"]
          and guest["wpa"]["passphrase"] == PASS["Guest"], "passphrase not applied")
check(json.dumps(by_name(state, "Neighbour"), sort_keys=True) == neighbour_before,
      "the unowned SSID changed")
check(set(state["writes"]) <= {"addobj wlansvc-list", "updobj wlansvc-list", "delobj wlansvc-list"},
      f"a write reached more than the WLAN list: {state['writes']}")
backup = Path(state_dir) / "ruckus-wlans/ap.xml"
saved = backup.read_text() if backup.is_file() else ""
check(backup.is_file() and (backup.stat().st_mode & 0o777) == 0o600
      and "Neighbour" in saved and "Stale" in saved and "Home" not in saved,
      f"the WLAN list before the change was not saved privately: {saved[:300]}")
check(not any(s in saved for s in (NEIGHBOUR_PASS, "stale-passphrase-material")),
      "the saved WLAN list holds a passphrase")

# A second apply changes nothing and keeps the first saved list.
state["writes"].clear()
code, result = run("apply", state, state_dir=state_dir)
check(code == 0 and result.get("status") == "matches" and not state["writes"], f"repeat: {code} {result}")
check(backup.read_text() == saved, "a later run overwrote the saved WLAN list")
code, result = run("plan", state, state_dir=state_dir)
check(code == 0 and result.get("status") == "matches" and not result.get("changes")
      and result.get("firmware"), f"check after apply: {code} {result}")

# Removing an SSID from the entry removes only that SSID; a changed network moves its VLAN.
less = {**DEVICE, "ssids": {"Home": {"network": "management"}}}
code, result = run("apply", state, device=less, state_dir=state_dir)
check(code == 0 and result.get("status") == "applied" and by_name(state, "Guest") is None
      and by_name(state, "Home")["attrs"]["vlan-id"] == "10"
      and json.dumps(by_name(state, "Neighbour"), sort_keys=True) == neighbour_before,
      f"remove one SSID: {code} {result} {[w['attrs'] for w in state['wlans']]}")

# A passphrase that differs is set again.
by_name(state, "Home")["wpa"]["passphrase"] = "changed-by-hand-material"
code, result = run("apply", state, device=less, state_dir=state_dir)
check(code == 0 and "passphrase differs" in text(result)
      and by_name(state, "Home")["wpa"]["passphrase"] == PASS["Home"], f"passphrase reset: {result}")

# Declaring the name of an unowned SSID is refused before any change, naming it.
state = ap_state()
clash = {**DEVICE, "ssids": {**DEVICE["ssids"], "Neighbour": {"network": "iot"}}}
code, result = run("apply", state, device=clash)
check(code == 3 and "Neighbour" in result.get("error", "") and not state["writes"],
      f"name clash: {code} {result} {state['writes']}")
code, result = run("plan", state, device=clash)
check(code == 3 and "Neighbour" in result.get("error", "") and not state["writes"],
      f"name clash in check mode: {code} {result}")

# Untested firmware: apply refuses before any change; check reports it and the differences.
state = ap_state(firmware="200.15.6.212")
code, result = run("apply", state)
check(code == 3 and "200.15.6.212" in result.get("error", "") and not state["writes"],
      f"untested firmware apply: {code} {result}")
code, result = run("plan", state)
check(code == 0 and "not one the role lists as tested" in text(result) and result.get("changes"),
      f"untested firmware check: {code} {result}")

# The certificate is pinned on first contact; a different pin stops the run before the login.
state = ap_state()
pinned_dir = tempfile.mkdtemp(prefix="hli-ruckus-pin-")
code, result = run("plan", state, state_dir=pinned_dir)
check(code == 0 and "hli-ap " in (Path(pinned_dir) / "ruckus-tls").read_text(), f"pin record: {result}")
Path(pinned_dir, "ruckus-tls").write_text("hli-ap " + "0" * 64 + "\n")
state = ap_state()
code, result = run("plan", state, state_dir=pinned_dir)
check(code == 3 and "certificate" in result.get("error", "") and not state["requests"],
      f"a different certificate: {code} {result} {state['requests']}")
state = ap_state()
code, result = run("plan", state, device={**DEVICE, "tls_fingerprint": "ab" * 32})
check(code == 3 and "tls_fingerprint" in result.get("error", "") and not state["requests"],
      f"a wrong tls_fingerprint: {code} {result}")

# Without ssids no WLAN is read or changed.
state = ap_state()
code, result = run("apply", state, device={"kind": "ruckus", "managed": True})
check(code == 0 and result.get("status") == "matches" and not state["writes"]
      and not any("wlansvc-list" in r for r in state["requests"]), f"no ssids: {code} {result}")

# Entries the model refuses before any request.
for bad, why in (({"ssids": {"Home": {"network": "iot", "vlan": 30}}}, "vlan in ssid"),
                 ({"ssids": {"Home": {"network": "iot", "security": "wep"}}}, "security"),
                 ({"ssids": {"Home": {"network": "nowhere"}}}, "network"),
                 ({"ssids": {"Home": {"network": "iot"}}, "bands": ["5"]}, "unknown key")):
    state = ap_state()
    code, result = run("apply", state, device={"kind": "ruckus", "managed": True, **bad})
    check(code == 3 and not state["writes"] and not state["requests"], f"{why}: {code} {result}")

# A wrong login fails without a change.
state = ap_state(login={"username": "admin", "password": "someone-elses"})
code, result = run("apply", state)
check(code == 2 and not state["writes"], f"wrong login: {code} {result}")

# No secret reaches any output.
secrets = list(PASS.values()) + [LOGIN["password"], NEIGHBOUR_PASS, "stale-passphrase-material"]
check(not any(s in out for out in OUTPUT for s in secrets), "a secret reached the output")

# The hooks, and the shared playbook running the kind through them.
for hook in ("access", "login", "reconcile", "run"):
    check((ROLE / f"tasks/{hook}.yml").is_file(), f"network-ruckus has no {hook} hook")

import yaml  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"


def playbook_run(state, ssids, stored, mode):
    fake = fake_ruckus.Fake(state)
    port = fake.start()
    play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
    play[0].pop("pre_tasks")
    play[0]["vars"] = {
        "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {"ap": {
            "kind": "ruckus", "managed": True, "ssids": ssids,
            "address": "127.0.0.1", "https_port": port}}}},
        "homelabinfra_infra": {"firewall": {"provider": "none"}},
        "homelabinfra_vault": {"network-devices": {"ap": {**LOGIN, **stored}}},
    }
    playbook = ROOT / f"ansible/playbooks/network/.gate-ruckus-{os.getpid()}.yml"
    try:
        playbook.write_text(yaml.safe_dump(play))
        proc = subprocess.run(
            [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook), "-e", f"mode={mode}"],
            capture_output=True, text=True, timeout=300,
            env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
                 "LAB_STATE_DIR": tempfile.mkdtemp(prefix="gate-ruckus-lab-")})
    finally:
        playbook.unlink(missing_ok=True)
        fake.stop()
    return proc.returncode, proc.stdout + proc.stderr


state = {"login": dict(LOGIN), "wlans": [wlan("Home", vlan=30, description=OWNER,
                                              encryption="wpa23-mixed", passphrase=PASS["Home"])]}
code, output = playbook_run(state, {"Home": {"network": "iot"}}, {"ssid/Home": PASS["Home"]}, "check")
check(code == 0 and "status: matches" in output and "200.19.7.11" in output
      and not state["writes"], f"playbook did not check the AP:\n{output[-3000:]}")
check(not any(s in output for s in secrets), "a secret reached the playbook output")

# An apply that declares an unowned SSID's name stops at its first check, before a passphrase
# for it is generated or stored (this playbook has no Vaultwarden session, so a store fails).
state = ap_state()
code, output = playbook_run(state, {"Neighbour": {"network": "iot"}}, {}, "apply")
check(code != 0 and "Neighbour" in output and "Bitwarden" not in output and not state["writes"],
      f"a clashing apply reached Vaultwarden or the AP:\n{output[-3000:]}")
check(not any(s in output for s in secrets), "a secret reached the clashing playbook output")

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network ruckus: ok")
