"""An Omada EAP under an Omada Controller: omada_ctl.py hands an entry with `type: ap` to `go`.

Mode controller: the controller adopts the AP (after the AP is given the inform URL over its
web interface, omada_ap.py inform), then its name and SSIDs are compared with the entry's
(plan) and made to match (apply). An SSID's VLAN is that of its mapped network, as in
standalone mode. The AP's management VLAN and address are written by no request: an adoption
that would move the AP to another management VLAN, or an adopted AP whose address differs from
its entry, is refused. Mode standalone with the AP still adopted: the controller forgets it, the
script drops the AP's recorded certificate and returns `then: bootstrap`; the caller
(tasks/reconcile-ap-rebootstrap.yml) sets the runner's login on it from a host on the AP's network
(omada_ap.py bootstrap) and applies the standalone configuration. A plan and an apply of that move
report the AP's `mac` first, so the caller reserves its address before the forget. An AP that a controller named in `other_controllers` holds is refused
with that controller's name.

The controller API paths below (eaps, setting/wlans, ssids) are those of Omada's web API; the
role README lists what the lab has not yet confirmed.
"""

from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
import time

import omada_ap_model as model

HERE = os.path.dirname(os.path.abspath(__file__))
BAND_BIT = {"2.4": 1, "5": 2, "6": 4}
PSK_VERSION = {"wpa2": 2, "wpa2-wpa3": 4}


def steps_to_controller(name, address, controller):
    return [f"give {name} ({address}) the controller's inform URL over its web interface",
            f"adopt {name} on controller {controller}",
            f"set {name}'s name and SSIDs through the controller"]


def steps_to_standalone(name, address, controller):
    return [f"forget {name} on controller {controller} (it resets to factory defaults)",
            f"give {name} its DHCP reservation for {address} and wait for it to answer",
            f"set {name}'s standalone login from its Vaultwarden item, from a host on its network",
            "apply its standalone configuration"]


def bands_of(eap):
    if not eap:  # before adoption the AP's radios are unknown: assume a dual-band AP
        return ["2.4", "5"]
    return ["2.4"] + (["5"] if eap.get("radioSetting5g") is not None else []) + (
        ["6"] if eap.get("radioSetting6g") else [])


def band_list(mask):
    return [b for b, bit in BAND_BIT.items() if int(mask) & bit]


def read_state(run, mac, group):
    """The controller's name and SSIDs for one adopted AP in omada_ap_model's state shape."""
    eap = run.api.call("GET", f"/sites/{run.site}/eaps/{mac}")
    state = {"identity": eap.get("name"), "radios": {}, "ssids": {}}
    rows = run.api.rows(f"/sites/{run.site}/setting/wlans/{group}/ssids") if group else []
    for row in rows:
        psk = row.get("pskSetting") or {}
        state["ssids"][row["name"]] = {
            "vlan": int(row.get("vlanId") or 0) if row.get("vlanEnable") else 0,
            "hidden": not row.get("broadcast", True), "bands": band_list(row.get("band", 3)),
            "security": {2: "wpa2", 4: "wpa2-wpa3"}.get(psk.get("versionPsk"), "other"),
            "passphrase": psk.get("securityKey", ""), "id": row["id"]}
    return eap, state


def group_name(run):
    return f"homelab-infra {run.name}"


def wlan_group(run):
    """The id of this AP's own WLAN group, or None before the job has made it. The job never
    changes a group other APs may use: SSIDs live only in the group it owns for this AP."""
    for group in run.api.rows(f"/sites/{run.site}/setting/wlans"):
        if group.get("name") == group_name(run):
            return group["id"]
    return None


def desired(run, eap):
    try:
        want = model.compile_desired(run.device, run.p.get("networks") or {},
                                     run.p.get("passphrases") or {},
                                     {"bands": bands_of(eap), "wpa3": True})
    except model.ConfigError as exc:
        raise run.Refused(f"network_devices.{run.name}: {exc}") from None
    if want["ssids"] is not None:
        # The controller owns each radio's state; only the SSIDs and the name are compared.
        want["radios"] = {}
    return want


def management_vlan(run, eap):
    """The VLAN the controller tags the AP's management traffic with; None when the AP has none
    (untagged on the port's native VLAN, which adoption leaves alone). Fields are the AP record's
    `mvlanSetting` {mode, lanNetworkId, bridgeVlan} and the older flat mvlanEnable/mvlanNetworkId."""
    setting = eap.get("mvlanSetting") or {}
    if not (setting.get("mode") == 1 or eap.get("mvlanEnable")):
        return None
    net_id = setting.get("lanNetworkId") or eap.get("mvlanNetworkId")
    for net in run.api.rows(f"/sites/{run.site}/setting/lan/networks"):
        if net.get("id") == net_id:
            return int(net.get("vlan") or 1)
    return int(setting.get("bridgeVlan") or eap.get("mvlanBridgeVlan") or 1)


def network_vlan_of(address, networks):
    """The VLAN of the network whose cidr holds the AP's address (VLAN 1 when none)."""
    ip = ipaddress.ip_address(str(address))
    for net in (networks or {}).values():
        try:
            if net.get("cidr") and ip in ipaddress.ip_network(net["cidr"], strict=False):
                return int(net.get("vlan") or 1)
        except ValueError:
            continue
    return 1


def ssid_body(name, ssid):
    return {"name": name, "band": sum(BAND_BIT[b] for b in ssid["bands"]),
            "guestNetEnable": False, "security": 3, "broadcast": not ssid["hidden"],
            "vlanEnable": True, "vlanId": ssid["vlan"],
            # Fields the controller requires on every SSID (its -1001 reply names them).
            "rateLimit": {"downLimitEnable": False, "downLimit": 0, "upLimitEnable": False,
                          "upLimit": 0},
            "macFilterEnable": False, "wlanScheduleEnable": False,
            "pskSetting": {"versionPsk": PSK_VERSION[ssid["security"]], "encryptionPsk": 3,
                           "gikRekeyPskEnable": False, "securityKey": ssid["passphrase"]}}


def apply_changes(run, mac, group, changes, state, want_ssids):
    base = f"/sites/{run.site}"
    if group is None and want_ssids:
        run.api.call("POST", f"{base}/setting/wlans", {"name": group_name(run), "clone": False})
        group = wlan_group(run)
        if group is None:
            raise run.Failed("the controller did not create the AP's WLAN group")
    if group and want_ssids and run.api.call("GET", f"{base}/eaps/{mac}").get("wlanId") != group:
        run.api.call("PATCH", f"{base}/eaps/{mac}", {"wlanId": group})
    for change in sorted(changes, key=lambda c: c["op"] != "remove"):
        if change["section"] == "identity":
            run.api.call("PATCH", f"{base}/eaps/{mac}", {"name": change["value"]})
        elif change["op"] == "remove":
            run.api.call("DELETE", f"{base}/setting/wlans/{group}/ssids/{state['ssids'][change['name']]['id']}")
        elif change["op"] == "add":
            run.api.call("POST", f"{base}/setting/wlans/{group}/ssids",
                         ssid_body(change["name"], change["ssid"]))
        else:
            run.api.call("PATCH", f"{base}/setting/wlans/{group}/ssids/{state['ssids'][change['name']]['id']}",
                         ssid_body(change["name"], change["ssid"]))


def ap_script(run, mode, extra_env=None, payload=None, settle="10"):
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "omada_ap.py"), mode, "--state-dir", run.opts.state_dir],
        input=json.dumps(payload or {"name": run.name, "device": run.device,
                                     "networks": run.p.get("networks") or {}}),
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "OMADA_AP_SETTLE": settle, **(extra_env or {})})
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = {"error": proc.stderr.strip()[-300:]}
    return proc.returncode, out


def held_elsewhere(run):
    """Name the other controller that has adopted the AP, if one has."""
    for other in run.p.get("other_controllers") or []:
        try:
            api = run.Api(other["url"], other["user"], other["password"])
            for site in api.rows("/sites"):
                for dev in api.rows(f"/sites/{site['id']}/devices"):
                    if dev.get("ip") == str(run.device["address"]) and not run.is_pending(dev):
                        return other["name"]
        except Exception:  # an unreachable other controller cannot be shown to hold it
            continue
    return None


def controller_mode(run, device):
    r, o = run.result, run.opts
    adopted = bool(device) and not run.is_pending(device)
    ctl = run.p["controller"]
    if not adopted:
        steps = steps_to_controller(run.name, run.device["address"], ctl.get("name", "controller"))
        holder = held_elsewhere(run)
        if holder:
            raise run.Refused(f"{run.name} is adopted by controller {holder}, not "
                              f"{ctl.get('name', 'controller')}; nothing was changed")
        r["changes"] = steps
        if not run.confirm:
            raise run.Refused(
                f"{run.name} is set to mode controller but is not adopted; nothing was changed. "
                "Run again with confirm_mode_change=true to: " + "; ".join(steps))
        r["status"] = "differs"
        if not ctl.get("inform_url"):
            raise run.Refused(f"network_devices.{run.name}.controller_address is required to adopt: "
                              "the address the AP reaches the controller on; nothing was changed")
        desired(run, {})  # a bad entry is refused before anything is sent
        if o.mode != "apply":
            return
        if not device:
            code, out = ap_script(run, "inform", payload={
                "name": run.name, "device": run.device, "inform_url": ctl["inform_url"]},
                extra_env={"OMADA_AP_SETTLE": "30"})
            if code != 0:
                raise run.Failed(f"omada_ap.py inform: {out.get('error', 'failed')}")
            device = run.wait(f"{run.name} appearing on the controller", run.find)
        # The AP no longer has the factory login, so the controller needs the one the AP holds.
        run.api.call("POST", f"/sites/{run.site}/cmd/devices/adopt",
                     {"mac": device["mac"], "username": os.environ.get("OMADA_USER", ""),
                      "password": os.environ.get("OMADA_PASSWORD", "")})
        run.wait(f"{run.name} connecting to the controller",
                 lambda: run.is_connected(run.find()))
        r["notes"].append(f"{run.name} adopted by the controller")
        device = run.find()
    mac = device["mac"]
    eap = run.api.call("GET", f"/sites/{run.site}/eaps/{mac}")
    if eap.get("ip") not in (None, str(run.device["address"])):
        raise run.Refused(f"the controller reports {run.name} at {eap.get('ip')}, not "
                          f"{run.device['address']}; the job never changes an AP's management "
                          "address")
    mvlan = management_vlan(run, eap)
    if mvlan not in (None, network_vlan_of(run.device["address"], run.p.get("networks"))):
        raise run.Refused(f"the controller gives {run.name} management VLAN {mvlan}, which is not "
                          "the VLAN of its address; the job never changes an AP's management VLAN")
    want = desired(run, eap)
    group = wlan_group(run)
    eap, state = read_state(run, mac, group)
    changes = model.diff(want, state)
    if want["ssids"] is not None and (group is None or eap.get("wlanId") != group):
        changes.insert(0, {"section": "group", "op": "group",
                           "describe": f"WLAN group {group_name(run)!r}: create and assign to the AP"})
    r["changes"] = r["changes"] or [c["describe"] for c in changes]
    if changes and r["status"] == "unchanged":
        r["status"] = "differs"
    if o.mode != "apply" or not changes:
        return
    if any(c["op"] in ("add", "set") and c["ssid"]["passphrase"] is None for c in changes):
        raise run.Refused("an SSID has no stored passphrase; the job generates and stores it "
                          "before applying")
    apply_changes(run, mac, group, [c for c in changes if c['section'] != 'group'], state,
                  want["ssids"] is not None)
    group = wlan_group(run)
    left = model.diff(want, read_state(run, mac, group)[1])
    if left:
        raise run.Failed("the controller still differs after the change: "
                         + "; ".join(c["describe"] for c in left))
    r["status"] = "applied"


def forget_pin(state_dir, alias):
    """Drop the AP's recorded HTTPS certificate: a factory reset makes a new one."""
    path = os.path.join(state_dir, "omada-ap-tls") if state_dir else ""
    if not path or not os.path.exists(path):
        return
    lines = open(path).read().splitlines()
    kept = [line for line in lines if line.partition(" ")[0] != alias]
    if kept != lines:
        open(path, "w").write("".join(line + "\n" for line in kept))


def leave_controller(run, device):
    r, o = run.result, run.opts
    ctl = run.p["controller"].get("name", "controller")
    steps = steps_to_standalone(run.name, run.device["address"], ctl)
    r["changes"], r["status"], r["mac"] = steps, "differs", device["mac"]
    if not run.confirm:
        raise run.Refused(f"{run.name} is set to mode standalone but controller {ctl} manages it; "
                          "nothing was changed. Run again with confirm_mode_change=true to: "
                          + "; ".join(steps))
    if o.mode != "apply":
        r["then"] = "none"
        return
    deadline = time.monotonic() + run.rejoin
    while True:
        try:
            run.api.call("POST", f"/sites/{run.site}/cmd/devices/{device['mac']}/forget", {})
            break
        except run.Failed as exc:  # -39131: still provisioning the AP; 502: the controller is busy
            if not ("-39131" in str(exc) or "HTTP 502" in str(exc)) or time.monotonic() >= deadline:
                raise
            time.sleep(5)
    forget_pin(run.opts.state_dir, f"hli-{run.name}")  # the reset AP makes a new certificate
    r["status"], r["then"] = "applied", "bootstrap"
    r["notes"].append(f"{run.name} forgotten on the controller; it is at factory defaults and "
                      "the job sets its standalone login next, from a host on its network")
