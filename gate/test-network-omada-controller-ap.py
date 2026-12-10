#!/usr/bin/env python3
"""An Omada EAP under a controller, against a fake controller API and a fake EAP web interface.

Checks: a controller-mode AP that is not adopted is refused without confirm_mode_change (the
steps are listed, nothing is sent to the controller or the AP); check mode with the option
changes nothing; apply gives the AP the inform URL, adopts it and sets its name and SSIDs, each
SSID on the VLAN of its mapped network, and a second apply sends nothing; an adopted AP's check
lists each difference without a write and apply fixes them; an AP another controller holds is
refused naming that controller; an entry that writes `management` is refused; a mode change to
standalone is refused without the option, then forgets the AP, waits for it at factory
defaults, sets the runner's login and returns `then: standalone`, and fails saying the AP is at
factory defaults when it never answers; no password reaches the output.

Guards against: an AP adopted or moved without the operator's confirmation, and SSIDs on the
controller that lose their VLAN.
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_omada_ap  # noqa: E402
from fake_omada_controller_ap import FakeApController  # noqa: E402

ENGINE = ROOT / "ansible/roles/network-omada/files/omada_ctl.py"
failures = []
CTL_PASSWORD = "controller-secret-pw"
LOGIN = {"username": "homelab-infra", "password": "ap-login-password-material"}
PASS = {"Home": "home-passphrase-material", "Guest": "guest-passphrase-material"}
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "iot": {"vlan": 30}, "guests": {"vlan": 40}}
DEVICE = {"kind": "omada", "type": "ap", "managed": True, "mode": "controller",
          "controller": "omada-controller", "identity": "ap-wall",
          "ssids": {"Home": {"network": "iot"},
                    "Guest": {"network": "guests", "bands": ["2.4"], "hidden": True,
                              "security": "wpa2"}}}


def check(condition, message):
    if not condition:
        failures.append(message)


class Lab:
    def __init__(self, **kwargs):
        self.state_dir = tempfile.mkdtemp(prefix="hli-omada-ctl-ap-")
        self.ap = {"login": dict(LOGIN), "rows": {"0": [], "1": []}, "l3": True}
        self.fake = fake_omada_ap.Fake(self.ap)
        self.port = self.fake.start()
        self.ctl = FakeApController(self.ap, address="127.0.0.1", password=CTL_PASSWORD, **kwargs)

    def run(self, mode, device=None, confirm=False, rejoin=3, others=None, inform=True):
        entry = {**(device or DEVICE), "address": "127.0.0.1", "https_port": self.port}
        payload = {"name": "ap-wall", "device": entry, "networks": NETWORKS, "passphrases": PASS,
                   "other_controllers": others or [],
                   "controller": {"url": self.ctl.url, "name": "omada-controller",
                                  "inform_url": "192.0.2.50" if inform else ""},
                   "confirm_mode_change": confirm, "rejoin_seconds": rejoin}
        env = {**os.environ, "OMADA_USER": LOGIN["username"], "OMADA_PASSWORD": LOGIN["password"],
               "OMADA_CTL_USER": "homelab-infra", "OMADA_CTL_PASSWORD": CTL_PASSWORD,
               "OMADA_AP_PAUSE": "0.01"}
        proc = subprocess.run([sys.executable, str(ENGINE), mode, "--state-dir", self.state_dir],
                              input=json.dumps(payload), capture_output=True, text=True, env=env,
                              timeout=120)
        both = proc.stdout + proc.stderr
        check(CTL_PASSWORD not in both and LOGIN["password"] not in both
              and PASS["Home"] not in both, f"{mode}: a secret reached the output")
        return proc.returncode, json.loads(proc.stdout)

    def stop(self):
        self.fake.stop()


def ssids(lab):
    return {s["name"]: s for s in lab.ctl.state["group_ssids"][lab.ctl.state["ap_group"]]}


# Not adopted, no confirmation: steps listed, nothing sent.
for mode in ("plan", "apply"):
    lab = Lab()
    code, out = lab.run(mode)
    check(code == 3 and "confirm_mode_change=true" in out.get("error", ""), f"{mode}: {code} {out}")
    check(any("adopt" in c for c in out["changes"]), f"{mode}: no steps listed: {out}")
    check(not lab.ctl.calls and not lab.ap.get("inform"), f"{mode} without confirmation sent something")
    lab.stop()

# Check with the option changes nothing.
lab = Lab()
code, out = lab.run("plan", confirm=True)
check(code == 0 and out["status"] == "differs" and out["then"] == "done", f"plan: {code} {out}")
check(not lab.ctl.calls and not lab.ap.get("inform"), "plan sent something")

# An entry that writes the management path is refused.
code, out = lab.run("plan", {**DEVICE, "management": {"network": "iot"}}, confirm=True)
check(code == 3 and "management" in out["error"], f"management key: {code} {out}")

# An adopted AP the controller tags with a management VLAN other than its address's is refused,
# changing nothing; an AP without one (untagged on its port) is not.
guard = Lab()
guard.ctl.state["adopted"] = True
guard.ctl.state["ap_mvlan"] = {"mvlanSetting": {"mode": 1, "lanNetworkId": "n5", "bridgeVlan": 5}}
guard.ctl.state["networks"].append({"id": "n5", "name": "m", "vlan": 5})
before = len(guard.ctl.calls)
code, out = guard.run("apply", confirm=True)
check(code == 3 and "management VLAN" in out["error"], f"mvlan: {code} {out}")
check(all(m == "GET" for m, _, _ in guard.ctl.calls[before:]), "the refused AP was written")

# Apply adopts and sets the name and SSIDs on their networks' VLANs.
code, out = lab.run("apply", confirm=True)
check(code == 0 and out["status"] == "applied", f"apply: {code} {out}")
check(lab.ap.get("inform") == "192.0.2.50" and lab.ctl.state["adopted"], "not informed or adopted")
rows = ssids(lab)
check(set(rows) == {"Home", "Guest"} and rows["Home"]["vlanId"] == 30 and rows["Guest"]["vlanId"] == 40
      and rows["Guest"]["broadcast"] is False and rows["Guest"]["band"] == 1
      and rows["Home"]["band"] == 3, f"SSIDs wrong: {rows}")
check(lab.ctl.state["ap_name"] == "ap-wall", "name not set")
peer = lab.ctl.state["group_ssids"]["g0"]
check(len(peer) == 1 and peer[0]["id"] == "peer1" and peer[0]["vlanId"] == 7 and
      all(m != "DELETE" and "g0" not in p for m, p, _ in lab.ctl.calls),
      f"the shared Default group was touched: {peer}")

# A second apply, and a check, send nothing.
before = len(lab.ctl.calls)
for mode in ("apply", "plan"):
    code, out = lab.run(mode, confirm=True)
    check(code == 0 and out["status"] == "unchanged" and not out["changes"], f"{mode} again: {code} {out}")
check(len(lab.ctl.calls) == before, "a repeat run wrote")

# Drift: check lists it without a write, apply fixes it.
ssids(lab)["Home"]["vlanId"] = 99
code, out = lab.run("plan")
check(code == 0 and out["status"] == "differs" and any("vlan" in c for c in out["changes"])
      and len(lab.ctl.calls) == before, f"plan drift: {code} {out}")
code, out = lab.run("apply")
check(code == 0 and out["status"] == "applied" and ssids(lab)["Home"]["vlanId"] == 30,
      f"apply drift: {code} {out}")

# An identity-only entry never moves the AP between WLAN groups.
lab.ctl.state["ap_group"] = "g0"
code, out = lab.run("apply", {k: v for k, v in DEVICE.items() if k != "ssids"} | {"identity": "ap-renamed"})
check(code == 0 and lab.ctl.state["ap_name"] == "ap-renamed" and lab.ctl.state["ap_group"] == "g0",
      f"identity-only moved the AP's group: {code} {out}")
lab.ctl.state["ap_group"] = "g1"
code, out = lab.run("apply")
check(code == 0 and lab.ctl.state["ap_name"] == "ap-wall", f"restore: {code} {out}")

# An AP whose address the controller reports differently is refused, nothing written.
before = len(lab.ctl.calls)
lab.ctl.address = "198.51.100.9"
ssids(lab)["Home"]["vlanId"] = 99
code, out = lab.run("apply")
lab.ctl.address = "127.0.0.1"
check(code in (2, 3) and len(lab.ctl.calls) == before, f"address change: {code} {out}")

# Leaving the controller: refused without the option, then forgotten and set up again.
standalone = {**DEVICE, "mode": "standalone"}
code, out = lab.run("apply", standalone)
check(code == 3 and "confirm_mode_change=true" in out["error"] and any("forget" in c for c in out["changes"]),
      f"standalone without confirm: {code} {out}")
check(lab.ctl.state["adopted"], "the AP was forgotten without confirmation")
code, out = lab.run("plan", standalone, confirm=True)
check(code == 0 and lab.ctl.state["adopted"], f"plan with confirm forgot it: {code} {out}")
code, out = lab.run("apply", standalone, confirm=True)
check(code == 0 and out["then"] == "standalone" and not lab.ctl.state["adopted"], f"leave: {code} {out}")
check(lab.ap["login"].get("md5") and lab.ap["login"]["username"] == LOGIN["username"],
      f"the runner's login was not set on the AP: {lab.ap['login']}")
code, out = lab.run("apply", standalone)
check(code == 0 and out["then"] == "standalone", f"standalone after: {code} {out}")
lab.stop()

# An AP that never answers again is at factory defaults.
lab = Lab(stay_down=True)
lab.run("apply", confirm=True)
code, out = lab.run("apply", standalone, confirm=True, rejoin=1)
check(code == 2 and "factory defaults" in out["error"], f"never rejoined: {code} {out}")
lab.stop()

# An AP another controller holds is refused, naming it.
lab = Lab()
other = Lab()
other.ctl.state["adopted"] = True
code, out = lab.run("apply", confirm=True, others=[
    {"name": "other-controller", "url": other.ctl.url, "user": "homelab-infra",
     "password": CTL_PASSWORD}])
check(code == 3 and "other-controller" in out["error"] and not lab.ctl.calls
      and not lab.ap.get("inform"), f"held elsewhere: {code} {out}")
lab.stop()
other.stop()

if failures:
    print("\n".join(failures))
    sys.exit(1)
print("ok")
