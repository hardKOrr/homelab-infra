#!/usr/bin/env python3
"""Check and apply a standalone Omada EAP against a fake HTTPS web interface.

Checks: check mode lists each difference (radios, SSIDs, identity) and changes nothing; apply
removes the factory SSIDs, adds the entry's on each radio an SSID's bands use, each on its
network's VLAN, switches those radios on and the unused ones off, reads back, and a second apply
changes nothing; it works while the AP answers the first requests after a login with its
`timeout` envelope; an entry without ssids never reads or changes SSIDs or radios; no request
touches the AP's management VLAN or address; the HTTPS certificate is pinned on first contact
and a different one stops the run before anything is sent; a controller-managed AP is refused
unchanged; mode controller does not even log in; a rename is refused, and bad type, band,
security, SSID name, a VLAN written in an SSID and a firmware without WPA3 are refused; bootstrap
sets a factory unit's login through forceChpwd and a configured admin/admin unit's through the
account page, refuses a foreign login and keeps one already set; the access hook returns the
HTTPS port and the shared playbook runs the type through its hooks; no passphrase reaches the
output.

Guards against: an AP change that locks the runner out or silently drops an SSID.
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

ROLE = ROOT / "ansible/roles/network-omada"
sys.path.insert(0, str(ROOT / "gate"))
sys.path.insert(0, str(ROLE / "files"))
import fake_omada_ap  # noqa: E402
from fake_omada_ap import row  # noqa: E402

failures = []
OUTPUT = []
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "management": {"vlan": 10}, "iot": {"vlan": 30}, "guests": {"vlan": 40}}
PASS = {"Home": "home-passphrase-material", "Guest": "guest-passphrase-material"}
LOGIN = {"username": "homelab-infra", "password": "ap-login-password-material"}
DEVICE = {"kind": "omada", "type": "ap", "managed": True,
          "ssids": {"Home": {"network": "iot"},
                    "Guest": {"network": "guests", "bands": ["2.4"], "hidden": True,
                              "security": "wpa2"}}}
STATE_DIR = tempfile.mkdtemp(prefix="hli-omada-ap-state-")
FAST = {"OMADA_AP_PAUSE": "0.01", "OMADA_AP_SETTLE": "5"}


def check(condition, message):
    if not condition:
        failures.append(message)


def factory_rows():
    return {"0": [row("TP-Link_2.4GHz_FF", key=1, security="open")],
            "1": [row("TP-Link_5GHz_FF", key=1, security="open")]}


def ap_state(**over):
    state = {"login": dict(LOGIN), "rows": factory_rows()}
    state.update(over)
    return state


def run(mode, state, device=None, passphrases=PASS, payload=None, env=None, state_dir=STATE_DIR):
    fake = fake_omada_ap.Fake(state)
    port = fake.start()
    try:
        entry = {**(device or DEVICE), "address": "127.0.0.1", "https_port": port}
        body = payload(entry) if payload else {"name": "ap", "device": entry,
                                               "networks": NETWORKS, "passphrases": passphrases}
        proc = subprocess.run(
            [sys.executable, str(ROLE / "files/omada_ap.py"), mode, "--state-dir", state_dir],
            input=json.dumps(body), capture_output=True, text=True, timeout=120,
            env={**os.environ, "OMADA_USER": LOGIN["username"],
                 "OMADA_PASSWORD": LOGIN["password"], **FAST, **(env or {})})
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


def names(state, radio):
    return sorted(r["ssidname"] for r in state["rows"][radio])


def by_name(state, radio, name):
    return next(r for r in state["rows"][radio] if r["ssidname"] == name)


# Check mode lists every difference and changes nothing.
state = ap_state(device_name="EAP615-Wall-FF")
code, result = run("plan", state, device={**DEVICE, "identity": "ap-wall"})
joined = text(result)
check(code == 0 and result["status"] == "differs", f"plan: {code} {result}")
for want in ("identity", "radio 2.4: off -> on", "radio 5: off -> on", "ssid Home: add on VLAN 30",
             "ssid Guest: add on VLAN 40", "ssid TP-Link_2.4GHz_FF: remove",
             "ssid TP-Link_5GHz_FF: remove"):
    check(want in joined, f"plan lacks {want!r}: {joined}")
check(state["writes"] == [], f"check mode wrote: {state['writes']}")

# Apply while the AP answers the first requests after each login with its timeout envelope: the
# factory SSIDs go, each SSID lands on its network's VLAN and bands, the radios follow, and the
# management VLAN and address are untouched.
state = ap_state(flaky=3)
code, result = run("apply", state)
check(code == 0 and result["status"] == "applied", f"apply: {code} {result}")
check(names(state, "0") == ["Guest", "Home"] and names(state, "1") == ["Home"],
      f"ssids after apply: {state['rows']}")
home, guest = by_name(state, "0", "Home"), by_name(state, "0", "Guest")
check(home["vlanid"] == 30 and guest["vlanid"] == 40 and by_name(state, "1", "Home")["vlanid"] == 30,
      "an SSID is not on its network's VLAN")
check(home["psk_version"] == 4 and home["psk_key"] == PASS["Home"] and guest["psk_version"] == 2
      and guest["ssidbcast"] == 0 and home["ssidbcast"] == 1, "SSID settings not applied")
check(state["radios"] == {"0": "on", "1": "on"}, f"radios: {state['radios']}")
check(all(w.split()[1] in ("wireless.basic", "wireless.ssids") for w in state["writes"])
      and state["mgmt"] == {"vlan": 10, "address": "192.0.2.50"}
      and not any("lan" in r for r in state["requests"] if r.startswith("POST")),
      f"a write reached more than the radios and SSIDs: {state['writes']} {state['requests']}")

# A second apply changes nothing.
state["writes"].clear()
code, result = run("apply", state)
check(code == 0 and result["status"] == "matches" and not state["writes"], f"repeat: {code} {result}")

# Removing an SSID from the entry removes it from the AP, and an entry that uses only 2.4 GHz
# switches the 5 GHz radio off.
less = {**DEVICE, "ssids": {"Home": {"network": "iot", "bands": ["2.4"]}}}
code, result = run("apply", state, device=less)
check(code == 0 and names(state, "0") == ["Home"] and names(state, "1") == []
      and state["radios"] == {"0": "on", "1": "off"}, f"removal: {code} {result} {state['rows']} {state['radios']}")

# A wrong passphrase, VLAN or hiding on an existing SSID is corrected in place.
state["rows"]["0"][0].update(vlanid=99, psk_key="old-old-old-old")
code, result = run("apply", state, device=less)
check(code == 0 and state["rows"]["0"][0]["vlanid"] == 30 and state["rows"]["0"][0]["psk_key"] == PASS["Home"],
      f"update: {code} {result}")

# An entry without ssids never reads or changes SSIDs or radios.
bare = {k: v for k, v in DEVICE.items() if k != "ssids"}
state = ap_state()
code, result = run("apply", state, device=bare)
check(code == 0 and state["rows"] == factory_rows() and state["writes"] == []
      and state["radios"] == {"0": "off", "1": "off"}, f"no ssids key: {code} {result} {state}")
check(not state.get("wlan_reads"), "an entry without ssids read the AP's SSIDs")

# The certificate is pinned on first contact (recorded above in STATE_DIR); a different one,
# or a wrong tls_fingerprint, stops the run before any request is sent.
pin_file = Path(STATE_DIR) / "omada-ap-tls"
check(pin_file.is_file() and "hli-ap " in pin_file.read_text(), "the certificate was not recorded")
other = tempfile.mkdtemp(prefix="hli-omada-ap-pin-")
(Path(other) / "omada-ap-tls").write_text("hli-ap " + "0" * 64 + "\n")
state = ap_state()
code, result = run("apply", state, state_dir=other)
check(code == 3 and "does not match" in result.get("error", "") and state["requests"] == [],
      f"changed certificate: {code} {result} {state['requests']}")
state = ap_state()
code, result = run("plan", state, device={**DEVICE, "tls_fingerprint": "ab" * 32})
check(code == 3 and state["requests"] == [], f"wrong tls_fingerprint: {code} {result}")
state = ap_state()
code, result = run("plan", state, device={**DEVICE, "tls_fingerprint": fake_omada_ap.fingerprint()},
                   state_dir=tempfile.mkdtemp(prefix="hli-omada-ap-nopin-"))
check(code == 0 and result["status"] == "differs", f"right tls_fingerprint: {code} {result}")

# With no state directory and no tls_fingerprint (the default bootstrap call) the certificate met
# first still holds for the rest of the run: a different one is rejected before any request.
import omada_ap  # noqa: E402

first, second = fake_omada_ap.Fake(ap_state()), fake_omada_ap.Fake(ap_state(), fresh_cert=True)
client = omada_ap.Ap("127.0.0.1", first.start(), [], "hli-ap", "", "")
second_port = second.start()
try:
    client.login(LOGIN["username"], LOGIN["password"])
    client.port = second_port
    try:
        client.login(LOGIN["username"], LOGIN["password"])
        check(False, "a changed certificate was accepted with no pin directory")
    except PermissionError:
        check(second.state["requests"] == [], f"a request reached the changed certificate: {second.state['requests']}")
finally:
    first.stop()
    second.stop()

# A missing passphrase is reported in check and refused in apply.
state = ap_state()
code, result = run("plan", state, passphrases={})
check(code == 0 and "generate and store" in text(result), f"missing passphrase plan: {result}")
code, result = run("apply", state, passphrases={})
check(code == 3 and not state["writes"], f"missing passphrase apply: {code} {result}")

# A rename is listed by check and refused by apply; the AP's own name is no difference.
named = {**DEVICE, "identity": "ap-wall"}
state = ap_state(device_name="EAP615-Wall-FF")
code, result = run("apply", state, device=named)
check(code == 3 and "cannot rename" in result.get("error", "") and not state["writes"],
      f"rename: {code} {result}")
code, result = run("apply", ap_state(device_name="ap-wall"), device=named)
check(code == 0 and "identity" not in text(result["changes"]), f"same name: {code} {result}")

# A controller-managed AP is refused and nothing changes; mode controller does not log in.
state = ap_state(controller="Omada Controller")
code, result = run("apply", state)
check(code == 3 and "forget" in result.get("error", "") and "factory" in result["error"]
      and not state["writes"], f"controller-managed: {code} {result}")
state = ap_state()
code, result = run("apply", state, device={**DEVICE, "mode": "controller"})
check(code == 0 and state["requests"] == [] and "neither read nor changed" in text(result),
      f"mode controller: {code} {result} {state['requests']}")

# A wrong login is refused and not retried.
state = ap_state()
code, result = run("plan", state, env={"OMADA_PASSWORD": "wrong-wrong"})
check(code == 2 and "refused the login" in result.get("error", "") and state["tries"] == 29,
      f"wrong login: {code} {result} {state['tries']}")


# Refusals, each naming the value and changing nothing.
def refuse(label, ssids, needle, **over):
    state = ap_state(**over)
    code, result = run("apply", state, device={**DEVICE, "ssids": ssids})
    check(code == 3 and needle in result.get("error", "") and not state["writes"],
          f"{label}: {code} {result}")


refuse("band", {"Home": {"network": "iot", "bands": ["6"]}}, "does not have")
refuse("security", {"Home": {"network": "iot", "security": "wep"}}, "wep")
refuse("wpa3 only", {"Home": {"network": "iot", "security": "wpa3"}}, "wpa2-wpa3")
refuse("empty name", {"": {"network": "iot"}}, "SSID ''")
refuse("long name", {"x" * 33: {"network": "iot"}}, "32 bytes")
refuse("vlan in ssid", {"Home": {"network": "iot", "vlan": 30}}, "vlan")
refuse("no wpa3", {"Home": {"network": "iot"}}, "lacks WPA3", wpa3=False)
refuse("network", {"Home": {"network": "nowhere"}}, "nowhere")
state = ap_state()
code, result = run("apply", state, passphrases={"Home": "short", "Guest": PASS["Guest"]})
check(code == 3 and "8 to 63" in result.get("error", "") and "short" not in result["error"]
      and not state["writes"], f"short passphrase: {code} {result}")


# Bootstrap: a factory unit's login becomes the seed login through forceChpwd, an admin/admin
# unit that is already configured through the account page; a foreign login is refused unchanged.
def boot(state):
    return run("bootstrap", state, payload=lambda e: {"name": "ap", "device": e, "login": LOGIN})


state = {"login": {"username": "admin", "password": "admin"}, "factory": True}
code, result = boot(state)
check(code == 0 and result["status"] == "applied" and state["writes"] == ["write forceChpwd", "write webserver"]
      and not state["factory"] and state["l3"], f"bootstrap factory: {code} {result} {state['writes']}")
state = {"login": {"username": "admin", "password": "admin"}}
code, result = boot(state)
check(code == 0 and result["status"] == "applied" and state["writes"] == ["write userAccount", "write webserver"]
      and state["login"]["username"] == LOGIN["username"] and state["l3"], f"bootstrap account: {code} {result}")
state["writes"].clear()
code, result = boot(state)
check(code == 0 and result["status"] == "matches" and not state["writes"], f"bootstrap again: {result}")
state["l3"] = False
code, result = boot(state)
check(code == 0 and result["status"] == "applied" and state["writes"] == ["write webserver"] and state["l3"],
      f"bootstrap switches Layer 3 access on for a unit that already has the login: {code} {result}")
state = {"login": {"username": "admin", "password": "someone-elses"}}
code, result = boot(state)
check(code == 3 and state["login"]["password"] == "someone-elses" and not state["writes"],
      f"bootstrap foreign: {code} {result}")
code, result = run("bootstrap", {"login": {"username": "admin", "password": "admin"}},
                   payload=lambda e: {"name": "ap", "device": e,
                                      "login": {"username": "x", "password": "Admin"}})
check(code == 3, f"bootstrap with the password admin: {code} {result}")

# No secret reaches any output.
check(not any(secret in out for out in OUTPUT
              for secret in list(PASS.values()) + [LOGIN["password"]]), "a secret reached the output")

# The hooks, and the shared playbook running an AP and a switch's login choice.
for hook in ("access", "reconcile", "bootstrap", "login"):
    check((ROLE / f"tasks/{hook}.yml").is_file(), f"network-omada has no {hook} hook")

import yaml  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
state = ap_state(radios={"0": "on", "1": "on"},
                 rows={r: [row("Home", 30, psk=PASS["Home"])] for r in ("0", "1")})
fake = fake_omada_ap.Fake(state)
port = fake.start()
play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
play[0].pop("pre_tasks")
play[0]["vars"] = {
    "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {"ap": {
        **{**DEVICE, "identity": "ap-wall", "ssids": {"Home": DEVICE["ssids"]["Home"]}},
        "address": "127.0.0.1", "https_port": port}}}},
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
             "LAB_STATE_DIR": tempfile.mkdtemp(prefix="gate-omada-ap-lab-")})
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
    "network_devices": {"ap": {**DEVICE, "address": "192.0.2.51"},
                        "switch": {"kind": "omada", "managed": True, "address": "192.0.2.13"}}}))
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
switch_login = json.loads(seed.read_text())["network-devices"]["switch"]
check(switch_login["username"] == "admin" and len(switch_login["password"]) == 32
      and "ssh_private_key" in switch_login and "backup_password" in switch_login
      and switch_login["password"] not in output, "switch prepare did not keep both key and administrator credentials")
before = seed.read_bytes()
code, output = play("prepare.yml")
check(code == 0 and seed.read_bytes() == before, "AP prepare rerun changed the seed file")

state = {"login": {"username": "admin", "password": "admin"}}
fake = fake_omada_ap.Fake(state)
port = fake.start()
args = ["-e", "device=ap", "-e", "kind=omada", "-e", "type=ap", "-e", "bootstrap_host=127.0.0.1",
        "-e", f"bootstrap_port={port}"]
code, output = play("bootstrap-device.yml", *args)
check(code == 0 and state["login"]["username"] == login["username"]
      and state["login"]["md5"] == fake_omada_ap.md5(login["password"]) and login["password"] not in output,
      f"AP bootstrap: {code}\n{output[-1500:]}")
code, output = play("bootstrap-device.yml", *args)
check(code == 0 and state["writes"] == ["write userAccount", "write webserver"], f"AP bootstrap rerun: {code} {state['writes']}")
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
