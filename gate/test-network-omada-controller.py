#!/usr/bin/env python3
"""An Omada switch under a controller, against a fake controller API and a fake switch CLI.

Checks: a controller-mode switch that is not adopted is refused without confirm_mode_change
(the steps are listed, nothing is sent); check mode with the option reports the steps and
changes nothing; apply sets the networks, gives the switch the inform URL, adopts it with
the site's Default network on VLAN 1, moves Default to the management VLAN, gives the
management interface its static address and sets the ports, and a second apply sends
nothing; a Default network that keeps its VLAN stops before any switch write, and another
network holding the management VLAN refuses the adoption; an
adopted switch's check lists each difference without a write and apply fixes them; a site
whose management VLAN other devices use refuses the adoption before any change; a mode
change to standalone is refused without the option, then forgets the switch and waits for it
to answer, and fails when it never does; a wrong controller login stops the run; no password
reaches the output. The #1209 malformed switch inform URL and silent discovery failure
are covered by host-only CLI inputs and the held URL in timeout diagnostics. The real
-39003 adoption rejection requires the device login; the 6.3 port handler requires isolated
VLAN profiles rather than VLAN overrides and must not receive unsupported FEC readback.

Guards against: adopting a switch whose management path the controller would move, and a
mode change that runs without the operator's confirmation.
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
import fake_omada  # noqa: E402
from fake_omada_controller import FakeController  # noqa: E402

ENGINE = ROOT / "ansible/roles/network-omada/files/omada_ctl.py"
FAKE = ROOT / "gate/fake_omada.py"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake-private-key-material\n-----END OPENSSH PRIVATE KEY-----"
PASSWORD = "controller-secret-pw"
failures = []
NETWORKS = {"default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"},
            "management": {"vlan": 99}, "iot": {"vlan": 30}, "servers": {"vlan": 20}}
P1, P2, UP = "two-gigabitEthernet 1/0/1", "two-gigabitEthernet 1/0/2", "ten-gigabitEthernet 1/0/9"
DEVICE = {
    "kind": "omada", "address": "192.0.2.13", "managed": True, "mode": "controller",
    "controller": "omada-controller", "identity": "sw-poe-13",
    "management": {"network": "management"},
    "ports": {UP: {"untagged": ["management"], "tagged": ["servers", "iot"], "pvid": "management"},
              P1: {"untagged": ["iot"], "pvid": "iot", "poe": True},
              P2: {"tagged": ["management"], "untagged": ["servers"], "pvid": "servers",
                   "poe": False}},
}


def check(condition, message):
    if not condition:
        failures.append(message)


class Lab:
    def __init__(self, **kwargs):
        self.dir = tempfile.TemporaryDirectory(prefix="hli-omada-ctl-")
        self.switch_file = Path(self.dir.name) / "switch.json"
        cfg = fake_omada.factory()
        cfg["mgmt"]["vlan"], cfg["gateway"] = 99, "192.0.2.1"
        self.switch_file.write_text(json.dumps({
            "host_key": "ssh-rsa AAAAfakekeyone", "running": cfg,
            "startup": copy.deepcopy(cfg), "log": []}))
        self.ctl = FakeController(str(self.switch_file), password=PASSWORD, **kwargs)
        self.state_dir = Path(self.dir.name) / "state"

    def run(self, mode, device=None, confirm=False, password=PASSWORD, rejoin=2, inform=True, device_password="device-secret-pw"):
        payload = {"name": "sw-poe-13", "device": device or DEVICE, "networks": NETWORKS,
                   "controller": {"url": self.ctl.url, "name": "omada-controller",
                                  "inform_url": inform if isinstance(inform, str) else ("192.0.2.50" if inform else "")},
                   "confirm_mode_change": confirm, "rejoin_seconds": rejoin}
        env = {**os.environ, "FAKE_OMADA_STATE": str(self.switch_file), "OMADA_USER": "admin",
               "OMADA_SSH_KEY": KEY, "OMADA_CTL_USER": "homelab-infra",
               "OMADA_CTL_PASSWORD": password, "OMADA_PASSWORD": device_password}
        proc = subprocess.run(
            [sys.executable, str(ENGINE), mode, "--state-dir", str(self.state_dir),
             "--runner-address", "203.0.113.10", "--ssh", str(FAKE)],
            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=120)
        check(not json.loads(self.switch_file.read_text()).get("unclean_disconnects"),
              f"{mode}: SSH disconnected without exiting the CLI")
        check(PASSWORD not in proc.stdout + proc.stderr and "fake-private-key" not in
              proc.stdout + proc.stderr, f"{mode}: a secret reached the output")
        return proc.returncode, json.loads(proc.stdout)

    def commands(self):
        return [c for _, c in json.loads(self.switch_file.read_text())["log"]]


# Not adopted, no confirmation: the steps are listed, the job fails, nothing is sent.
for mode in ("plan", "apply"):
    lab = Lab()
    code, out = lab.run(mode)
    check(code == 3 and "confirm_mode_change=true" in out.get("error", ""), f"{mode}: {code} {out}")
    check(any("adopt" in c for c in out["changes"]), f"{mode}: no steps listed: {out}")
    check(not lab.ctl.calls and not lab.commands(), f"{mode} without confirmation sent something")

# Without a controller address the adoption is refused before anything is written.
for mode in ("plan", "apply"):
    lab = Lab()
    code, out = lab.run(mode, confirm=True, inform=False)
    check(code == 3 and "controller_address" in out["error"], f"no address {mode}: {code} {out}")
    check(not lab.ctl.calls and not lab.commands(), f"{mode} without an address wrote something")

# Check mode with the option reports the steps and changes nothing.
lab = Lab()
code, out = lab.run("plan", confirm=True)
check(code == 0 and out["status"] == "differs" and out["then"] == "done", f"plan: {code} {out}")
check(not lab.ctl.calls and not lab.commands(), "plan sent something")

# An initialized switch requires its device login, independently of the controller login.
missing = Lab()
code, out = missing.run("apply", confirm=True, device_password="")
check(code != 0 and not missing.ctl.state["adopted"], "adopt accepted a missing device login")

# Lab #1209: a factory switch informs only from VLAN 1, 6.3 keeps its static address only
# while Default is VLAN 1, refuses to move its management interface to a static address in
# the same subnet, and a port's native VLAN changed first cuts the switch off. So adoption
# runs with Default on VLAN 1, and Default then moves to the management VLAN, carrying the
# management interface and the uplink's native VLAN together.
SWITCH = "/sites/s1/switches/AA-BB-CC-00-00-13"
fresh = Lab()
fresh.ctl.state["networks"][0]["vlan"] = 99  # another switch already moved Default
code, out = fresh.run("apply", confirm=True)
paths = [(m, p) for m, p, _ in fresh.ctl.calls]
default_writes = [i for i, mp in enumerate(paths) if mp == ("PATCH", "/sites/s1/setting/lan/networks/n1")]
adopt_at = paths.index(("POST", "/sites/s1/cmd/devices/adopt"))
first_port = next(i for i, (m, p) in enumerate(paths) if "/ports/" in p)
check(code == 0 and out["status"] == "applied" and fresh.ctl.state["networks"][0]["vlan"] == 99,
      f"Default not back on the management VLAN: {code} {out}")
check(len(default_writes) == 2 and default_writes[0] < adopt_at < default_writes[1] < first_port,
      f"Default not on VLAN 1 for adoption, then management before ports: {paths}")
check(not any("/config/services" in p or p.startswith(SWITCH + "/networks") for _, p in paths),
      f"sent a management interface write after an imported address: {paths}")

# Without the imported address the adopted switch gets DHCP with fallback 192.168.0.1; its
# management interface is made static with the entry's address before any port write.
dhcp = Lab(import_address=False)
code, out = dhcp.run("apply", confirm=True)
paths = [(m, p) for m, p, _ in dhcp.ctl.calls]
iface = dhcp.ctl.state["interfaces"][0]["ip"]
check(code == 0 and iface == {"mode": 0, "ip": "192.0.2.13", "netmask": "255.255.255.0",
                              "gateway": "192.0.2.1", "fallback": False}, f"address: {iface}")
check(paths.index(("PATCH", SWITCH + "/networks/if1"))
      < next(i for i, (m, p) in enumerate(paths) if "/ports/" in p),
      f"management address set after ports: {paths}")

# A Default network already written once reads back its IPv6 block without `proto`.
again = Lab()
again.ctl.state["networks"][0]["lanNetworkIpv6Config"] = {"enable": 0}
code, out = again.run("apply", confirm=True)
check(code == 0 and again.ctl.state["networks"][0]["vlan"] == 99, f"stored IPv6 block: {code} {out}")

# A Default network PATCH that does not take stops before any switch setting or port.
stuck = Lab(ignore_default_vlan=True)
code, out = stuck.run("apply", confirm=True)
check(code == 2 and "still has VLAN 1" in out.get("error", ""), f"unchanged Default: {code} {out}")
check(not any(m != "GET" and SWITCH in p for m, p, _ in stuck.ctl.calls),
      "an unchanged Default network was followed by switch writes")

# Another network already holding the management VLAN refuses the adoption unchanged.
held = Lab()
held.ctl.state["networks"].append({"id": "n99", "name": "homelab-vlan-99", "vlan": 99})
code, out = held.run("apply", confirm=True)
check(code == 3 and any("Default network must carry" in m for m in out["refused"])
      and not held.ctl.calls and not held.commands(), f"held management VLAN: {code} {out}")

# An adopted record that still differs writes no switch settings or ports.
other = Lab()
other.ctl.state["networks"].append({"id": "n5", "name": "other", "vlan": 5})
other.ctl.state["switch"]["mvlanNetworkId"] = "n5"
code, out = other.run("apply", confirm=True)
check(code == 2 and other.ctl.state["adopted"] and "management VLAN is 5" in out.get("error", ""),
      f"adopted mismatch: {code} {out}")
check(not any(m != "GET" and SWITCH in p for m, p, _ in other.ctl.calls),
      "an adopted mismatch wrote switch settings or ports")

# A switch already adopted with management on the Default network, as on the lab.
def matching_management(lab):
    lab.ctl.state["networks"][0]["vlan"] = 99
    return lab

lab = matching_management(Lab())
code, out = lab.run("apply", confirm=True)
check(code == 0 and out["status"] == "applied", f"apply: {code} {out}")
paths = [(m, p) for m, p, _ in lab.ctl.calls]
first_adopt = paths.index(("POST", "/sites/s1/cmd/devices/adopt"))
check(all("/setting" in p for _, p in paths[:first_adopt]) and first_adopt >= 2,
      f"networks and management were not set before adoption: {paths}")
check("mgmtVlan" not in lab.ctl.state["setting"], "a site management VLAN was written")
check({n["vlan"] for n in lab.ctl.state["networks"]} == {99, 30, 20}, "networks missing")
check("controller inform-url 192.0.2.50" in lab.commands(), "no inform URL given")
check("controller discover" in lab.commands(), "discovery was not enabled")
sw = lab.ctl.state["switch"]
check(sw["name"] == "sw-poe-13" and sw["ports"][1]["poe"] == 0, f"settings not applied: {sw}")
check(sw["ports"][0]["tagNetworkIds"] == [] and sw["ports"][0]["nativeNetworkId"] ==
      next(n["id"] for n in lab.ctl.state["networks"] if n["vlan"] == 30), "port 1 wrong")

# Real 6.3 uses profiles for VLANs and rejects unsupported FEC values from readback.
check(lab.ctl.state["profiles"][0] == {"id": "all", "name": "All", "vlanConfigEnable": False},
      "the shared All profile was changed")
profiles = [p for p in lab.ctl.state["profiles"] if p["id"] != "all"]
check(len(profiles) == len(DEVICE["ports"]) and len({p["name"] for p in profiles}) == len(profiles),
      "declared ports share a mutable profile")
check(all(sw["ports"][n - 1]["flowControlEnable"] for n in (1, 2, 9)),
      "port writes discarded unrelated settings")
check(not any("/config/services" in p for _, p in paths), "sent unproven management write")

# Firmware appends its own query: never pass a URL query, path or port to the CLI.
for url in ("192.0.2.50?dPort=29810&mPort=0&omadacId=old",
            "https://192.0.2.50:8043/path?dPort=29810&omadacId=old"):
    probe = matching_management(Lab())
    code, out = probe.run("apply", confirm=True, inform=url)
    check(code == 0 and "controller inform-url 192.0.2.50" in probe.commands(),
          f"host-only inform: {code} {out}")

# Lab failure #1209: a switch never appears, so quote what it actually holds.
probe = Lab()
probe.ctl.state["hide_pending"] = True
code, out = probe.run("apply", confirm=True, rejoin=0)
check(code == 2 and "rejoin_seconds (0)" in out.get("error", "") and
      "show controller:\nCloud-Based Controller Management : Disabled\n"
      "Inform URL/IP Address : 192.0.2.50?dPort=29810&mPort=0&omadacId=fakecontrollerid"
      in out.get("error", ""),
      f"missing switch diagnostics: {code} {out}")
check(not probe.ctl.state["adopted"], "timeout adopted a missing switch")

# A second apply sends nothing.
before = len(lab.ctl.calls)
code, out = lab.run("apply", confirm=True)
check(code == 0 and out["status"] == "unchanged" and len(lab.ctl.calls) == before,
      f"second apply: {code} {out}")

# Check lists a difference on an adopted switch and writes nothing.
lab.ctl.state["switch"]["ports"][1]["poe"] = 1
before = len(lab.ctl.calls)
code, out = lab.run("plan")
check(code == 0 and out["status"] == "differs" and any("poe" in c for c in out["changes"])
      and len(lab.ctl.calls) == before, f"plan on adopted: {code} {out}")
code, out = lab.run("apply")
check(code == 0 and out["status"] == "applied" and lab.ctl.state["switch"]["ports"][1]["poe"] == 0,
      f"apply on adopted: {code} {out}")

# The switch record, not ipSetting.vlan or a site setting, owns management; with no
# management VLAN of its own a switch uses the Default network. Later drift refuses both
# check and apply before writing, even with mode-change confirmation.
for record, drifted in (({"mvlanNetworkId": "n1"}, False), ({"mvlanSetting": {"mode": 0}}, False),
                        ({"mvlanEnable": False}, False), ({"mvlanNetworkId": "iot"}, True),
                        ({"mvlanSetting": {"mode": 1, "bridgeVlan": 30}}, True)):
    drift = matching_management(Lab())
    drift.run("apply", confirm=True)
    if record.get("mvlanNetworkId") == "iot":
        record = {"mvlanNetworkId": next(n["id"] for n in drift.ctl.state["networks"] if n["vlan"] == 30)}
    drift.ctl.state["switch"].update(record)
    before = len(drift.ctl.calls)
    for mode in ("plan", "apply"):
        code, out = drift.run(mode, confirm=True)
        if drifted:
            check(code == 3 and "management VLAN" in out.get("error", "")
                  and len(drift.ctl.calls) == before, f"management drift wrote: {code} {out}")
        else:
            check(code == 0 and out["status"] == "unchanged", f"{record} misread: {code} {out}")

# Settings that would cut the management VLAN off a port that carries it are refused
# before any PATCH.
lab = matching_management(Lab())
lab.run("apply", confirm=True)
mgmt_id = next(n["id"] for n in lab.ctl.state["networks"] if n["vlan"] == 99)
cases = {
    "removal": (lambda d: d["ports"].__setitem__(UP, {"tagged": ["servers"], "pvid": "servers"}),
                "management VLAN"),
    "retag": (lambda d: d["ports"].__setitem__(UP, {"tagged": ["management", "servers"],
                                                    "pvid": "management"}), "tagging"),
    "pvid": (lambda d: d["ports"].__setitem__(UP, {"tagged": ["management"], "pvid": "iot"}),
             "PVID"),
}
for name, (edit, word) in cases.items():
    dev = copy.deepcopy(DEVICE)
    edit(dev)
    before = len(lab.ctl.calls)
    for mode in ("plan", "apply"):
        code, out = lab.run(mode, dev)
        check(code == 3 and any(word in m for m in out["refused"]), f"{name} {mode}: {code} {out}")
    check(len(lab.ctl.calls) == before, f"{name}: a write was sent before the refusal")

# Default changes are site-wide: another adopted AP/switch can depend on it through
# management or a port profile. Summary records cannot prove independence, so refuse
# even without dependency fields, before controller mutations or switch commands.
for kind in ("ap", "switch"):
    for default_vlan in (1, 99):
        peer = Lab()
        peer.ctl.state["networks"][0]["vlan"] = default_vlan
        peer.ctl.state["others"] = [{"mac": "AA-BB-CC-00-00-99", "ip": "192.0.2.99",
                                     "type": kind, "mvlanNetworkId": "n1",
                                     "statusCategory": 0 if kind == "switch" else 1}]
        for mode in ("plan", "apply"):
            code, out = peer.run(mode, confirm=True)
            check(code == 3 and any("other adopted devices" in m for m in out["refused"]),
                  f"shared Default {kind} VLAN {default_vlan} {mode}: {code} {out}")
            check(not peer.ctl.calls and not peer.commands(),
                  "shared Default refusal wrote controller or switch state")

# A controller network for the management VLAN with another gateway refuses the adoption.
lab = Lab()
lab.ctl.state["networks"].append({"id": "n99", "name": "mgmt", "vlan": 99, "gateway": "192.0.2.254"})
code, out = lab.run("apply", confirm=True)
check(code == 3 and out["refused"] and "gateway" in out["refused"][0], f"guard: {code} {out}")
check(not lab.ctl.calls[-1:] or lab.ctl.calls[-1][0] == "GET", "the refused adoption wrote something")
check(not lab.commands(), "the refused adoption changed the switch")

# Controller to standalone: refused without the option, then forgotten and awaited.
standalone = {**DEVICE, "mode": "standalone"}
lab = Lab()
lab.run("apply", confirm=True)
code, out = lab.run("apply", standalone)
check(code == 3 and "confirm_mode_change=true" in out["error"] and any("forget" in c for c in out["changes"]),
      f"standalone without confirm: {code} {out}")
check(lab.ctl.state["adopted"], "the switch was forgotten without confirmation")
code, out = lab.run("plan", standalone, confirm=True)
check(code == 0 and lab.ctl.state["adopted"], f"plan with confirm forgot it: {code} {out}")
code, out = lab.run("apply", standalone, confirm=True)
check(code == 0 and out["then"] == "standalone" and not lab.ctl.state["adopted"],
      f"standalone with confirm: {code} {out}")
# Not under a controller any more: the caller carries on with the standalone run.
code, out = lab.run("apply", standalone)
check(code == 0 and out["then"] == "standalone", f"standalone after: {code} {out}")

# A switch that never answers again is at factory defaults.
lab = Lab(stay_down=True)
lab.run("apply", confirm=True)
code, out = lab.run("apply", standalone, confirm=True, rejoin=1)
check(code == 2 and "factory defaults" in out["error"], f"never rejoined: {code} {out}")

# A refused controller login stops the run.
lab = Lab()
code, out = lab.run("plan", confirm=True, password="wrong")
check(code == 2 and "refused" in out["error"], f"wrong login: {code} {out}")

if failures:
    print("\n".join(failures))
    sys.exit(1)
print("ok")
