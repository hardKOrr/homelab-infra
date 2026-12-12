#!/usr/bin/env python3
"""Check or apply an Omada switch or EAP through its Omada Controller, and move it between modes.

Usage: omada_ctl.py plan|apply --state-dir DIR [--runner-address IP] [--ssh SSH] < in.json

in.json is {"name", "device": network_devices.<name>, "networks": networks:, "controller":
{"url", "site"}, "confirm_mode_change": bool, "rejoin_seconds": int}. The controller login is
OMADA_CTL_USER / OMADA_CTL_PASSWORD and the switch's own SSH login OMADA_USER / OMADA_SSH_KEY
(omada.py, which this script runs for `reach` and `inform`). Nothing secret is printed. The
result is one JSON object: changes, refused, notes, status, then. Exit 0 on success, 3 when
a refusal stops the run (nothing was changed by it), 2 on any other failure.

`then` is `standalone` when the switch is not under a controller and the caller carries on
with omada.py, and `done` when this script managed the switch through the controller.

mode controller, adopted: the declared networks, identity, port VLANs and PoE are compared
with the controller's configuration for the switch (plan) and made to match (apply).
mode controller, not adopted: refused unless confirm_mode_change; then, on apply, the networks
are set on the controller, the switch is given the controller's inform URL over its CLI, the
controller adopts it with the site's Default network on VLAN 1, and Default then moves to the
management VLAN. Ports are set only if the adopted record's management VLAN then matches.
mode standalone with a `controller` that has adopted the switch: refused unless
confirm_mode_change; then, on apply, the controller forgets it and the script waits up to
rejoin_seconds for the runner to log in to the switch again.

An entry with `type: ap` is handled by omada_ctl_ap.py (the AP's own login is OMADA_USER /
OMADA_PASSWORD; the input adds "passphrases" and "other_controllers").

The Omada Controller paths used are those of its web API (/<omadacId>/api/v2); see the role
README for what the lab has confirmed.
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import http.cookiejar

import omada_ctl_ap as ap
import omada_model as model
from omada_ctl_device import default_network, management_vlan
import omada_ctl_ports

HERE = os.path.dirname(os.path.abspath(__file__))


class Refused(Exception):
    pass


class Failed(Exception):
    pass


class Api:
    """The controller's web API with one logged-in session."""

    def __init__(self, url, user, password):
        self.base = url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        self.headers = {"Content-Type": "application/json"}
        status, info = self.raw("GET", self.base + "/api/info")
        cid = (info.get("result") or {}).get("omadacId")
        if status != 200 or not cid:
            raise Failed(f"{self.base}/api/info gave no controller id (HTTP {status})")
        self.api = f"{self.base}/{cid}/api/v2"
        status, reply = self.raw("POST", self.api + "/login",
                                 {"username": user, "password": password})
        if status != 200 or reply.get("errorCode", -1) != 0:
            raise Failed(f"the controller refused the stored admin login (HTTP {status}, "
                         f"errorCode {reply.get('errorCode')})")
        self.headers["Csrf-Token"] = (reply.get("result") or {}).get("token", "")

    def raw(self, method, url, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, {}
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Failed(f"{method} {url}: {error}") from None

    def call(self, method, path, body=None):
        status, reply = self.raw(method, self.api + path, body)
        if status != 200 or reply.get("errorCode", -1) != 0:
            raise Failed(f"{method} {path}: HTTP {status}, errorCode {reply.get('errorCode')}"
                         + (f": {reply['msg']}" if reply.get("msg") else ""))
        return reply.get("result")

    def rows(self, path):
        result = self.call("GET", path + ("&" if "?" in path else "?")
                           + "currentPage=1&currentPageSize=200")
        return (result or {}).get("data", []) if isinstance(result, dict) else result or []


def is_pending(device) -> bool:
    """A device record in the controller's Pending state: `statusCategory` 2 (`status` 20)."""
    return (device or {}).get("statusCategory") == 2


def is_connected(device) -> bool:
    """`statusCategory` 1: the controller manages the device and it answers."""
    return (device or {}).get("statusCategory") == 1


def port_number(name: str) -> int:
    return int(name.rsplit("/", 1)[1])


def controller_state(api, site, mac, networks) -> dict:
    """The controller's configuration for one adopted switch in omada_model's state shape."""
    by_id = {n["id"]: n["vlan"] for n in networks}
    sw = api.call("GET", f"/sites/{site}/switches/{mac}")
    ip = sw.get("ipSetting") or {}
    state = {"identity": sw.get("name"), "ntp": None, "mgmt_vlan": management_vlan(sw, networks, switch=True),
             "address": ip.get("configIp", ip.get("ip")),
             "mask": ip.get("configMask", ip.get("mask")), "gateway": ip.get("gateway"),
             "vlans": set(by_id.values()), "ports": {}}
    ports = api.call("GET", f"/sites/{site}/switches/{mac}/ports")
    state["raw_ports"] = {p["port"]: p for p in ports}
    for port in ports:
        member = {by_id[i]: "tagged" for i in port.get("tagNetworkIds", []) if i in by_id}
        member.update({by_id[i]: "untagged" for i in port.get("untagNetworkIds", []) if i in by_id})
        native = by_id.get(port.get("nativeNetworkId"), 1)
        member[native] = member.get(native, "untagged")
        state["ports"][port["port"]] = {"member": member, "pvid": native,
                                        "poe": bool(port.get("poe", 1))}
    return state


def steps_to_controller(name, address, controller):
    return [f"set the controller's networks and management VLAN for {name}",
            f"set the controller's inform URL on {name} ({address}) over its CLI",
            f"adopt {name} on controller {controller}",
            f"set {name}'s ports through the controller"]


def steps_to_standalone(name, address, controller):
    return [f"forget {name} on controller {controller} (it resets to factory defaults)",
            f"wait for {name} to answer at {address} with the runner's login",
            "apply its standalone configuration"]


class Run:
    Refused, Failed, Api = Refused, Failed, Api
    is_pending, is_connected = staticmethod(is_pending), staticmethod(is_connected)

    def __init__(self, opts, payload):
        self.opts, self.p = opts, payload
        self.name, self.device = payload["name"], payload["device"]
        self.confirm = bool(payload.get("confirm_mode_change"))
        self.rejoin = int(payload.get("rejoin_seconds", 600))
        self.result = {"device": self.name, "mode": opts.mode, "changes": [], "refused": [],
                       "notes": [], "status": "unchanged", "then": "done"}
        self.api = self.site = None

    def omada(self, mode, *extra, device=None):
        env = {**os.environ}
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "omada.py"), mode, "--state-dir",
             self.opts.state_dir, "--runner-address", self.opts.runner_address,
             "--ssh", self.opts.ssh, *extra],
            input=json.dumps({"name": self.name, "device": device or self.device,
                              "networks": self.p.get("networks") or {}}),
            capture_output=True, text=True, env=env, timeout=300)
        try:
            out = json.loads(proc.stdout)
        except ValueError:
            out = {"error": proc.stderr.strip()[-300:]}
        if proc.returncode != 0:
            raise Failed(f"omada.py {mode}: {out.get('error', 'failed')}")
        return out

    def connect(self):
        ctl = self.p["controller"]
        user, password = os.environ["OMADA_CTL_USER"], os.environ["OMADA_CTL_PASSWORD"]
        self.api = Api(ctl["url"], user, password)
        sites = self.api.rows("/sites")
        wanted = ctl.get("site") or "Default"
        found = [s for s in sites if s.get("name") == wanted]
        if not found:
            raise Refused(f"the controller has no site {wanted!r} (network_devices."
                          f"{self.name}.site); nothing was changed")
        self.site = found[0]["id"]

    def find(self):
        address = str(self.device["address"])
        mine = [d for d in self.api.rows(f"/sites/{self.site}/devices") if d.get("ip") == address]
        return mine[0] if mine else None

    def wait(self, what, test):
        deadline = time.monotonic() + self.rejoin
        while True:
            value = test()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise Failed(f"{what} did not happen within rejoin_seconds ({self.rejoin})")
            time.sleep(min(2, max(0.1, deadline - time.monotonic())))

    # -- mode controller ----------------------------------------------------------------
    def desired(self):
        try:
            want = model.compile_desired(self.device, self.p.get("networks") or {})
        except model.ConfigError as exc:
            raise Refused(f"network_devices.{self.name}: {exc}") from None
        if want["ntp"]:
            raise Refused(f"network_devices.{self.name}: ntp_client is a site setting on the "
                          "controller, not a switch setting; remove it from this entry")
        if not want["management"]:
            raise Refused(f"network_devices.{self.name}: a switch under a controller needs "
                          "`management` so the job can tell the controller its network")
        return want

    def vlans_needed(self, want):
        """Networks to create; the site's Default network carries VLAN 1 or the management VLAN."""
        needed = set()
        for port in want["ports"].values():
            needed |= set(port["member"]) | ({port["pvid"]} if port["pvid"] else set())
        return sorted(needed - {1, want["management"]["vlan"]})

    def adoption_refusals(self, want, networks):
        """Controller settings that would move the switch's management path on adoption."""
        mgmt, refused = want["management"], []
        by_vlan = {n["vlan"]: n for n in networks}
        net = by_vlan.get(mgmt["vlan"])
        if net and net.get("gateway") not in (None, "", mgmt["gateway"]):
            refused.append(f"the controller's network for VLAN {mgmt['vlan']} has gateway "
                           f"{net['gateway']}, not {mgmt['gateway']}")
        # Site summaries cannot prove that another device's management interface or
        # port profiles are independent of Default. Fail closed, even when disconnected.
        others = [d for d in self.api.rows(f"/sites/{self.site}/devices")
                  if d.get("ip") != str(self.device["address"]) and not is_pending(d)]
        if others:
            refused.append("other adopted devices on the site may depend on the Default "
                           "network; refusing its site-wide VLAN change")
        default = default_network(networks)
        if default is None:
            refused.append("the controller has no Default network to carry the management VLAN")
        elif net and net is not default:
            refused.append(f"the controller's network {net.get('name')} holds the management "
                           f"VLAN {mgmt['vlan']}, which the site's Default network must carry; "
                           f"remove {net.get('name')} on the controller")
        return refused

    def set_default_vlan(self, vlan):
        """Give the site's Default network `vlan`; every device's management interface and
        each port's native VLAN that refer to it move with it in one push per device.

        Adoption needs Default on VLAN 1: a factory switch informs only from its VLAN 1
        interface, and the controller keeps that interface's static address only when
        Default's VLAN matches it (otherwise it gives the switch DHCP with fallback
        192.168.0.1). After adoption Default moves to the management VLAN, which carries
        the switch's management and its uplink's native VLAN together over the untagged
        uplink. Moving the management interface alone is refused by 6.3 for a static
        address in the same subnet (-33555), and changing a port's native VLAN first cuts
        the switch off.
        """
        path = f"/sites/{self.site}/setting/lan/networks"
        default = default_network(self.api.rows(path))
        if default["vlan"] == vlan:
            return
        body = {k: default[k] for k in (
            "name", "purpose", "interfaceIds", "vlanType", "application", "isolation",
            "allLan", "gatewaySubnet", "dhcpSettings") if k in default}
        for flag in ("igmpSnoopEnable", "fastLeaveEnable", "mldSnoopEnable", "dhcpL2RelayEnable"):
            body[flag] = bool(default.get(flag, False))
        # 6.3 requires the IPv6 block with `proto`, and its GET returns the block without it.
        ipv6 = dict(default.get("lanNetworkIpv6Config") or {"enable": 0})
        ipv6["proto"] = ipv6.get("proto") or "none"
        body["lanNetworkIpv6Config"] = ipv6
        body["vlan"] = vlan
        self.api.call("PATCH", f"{path}/{default['id']}", body)
        now = default_network(self.api.rows(path))
        if not now or now.get("vlan") != vlan:
            raise Failed(f"the controller's Default network still has VLAN "
                         f"{(now or {}).get('vlan')} after setting it to {vlan}")
        self.result["notes"].append(f"the controller's Default network now carries VLAN {vlan}")

    def controller_mode(self, device, want):
        r, o = self.result, self.opts
        mac = (device or {}).get("mac")
        adopted = bool(device) and not is_pending(device)
        networks = self.api.rows(f"/sites/{self.site}/setting/lan/networks")
        if not adopted:
            steps = steps_to_controller(self.name, self.device["address"],
                                        self.p["controller"].get("name", "controller"))
            if not self.confirm:
                r["changes"] = steps
                raise Refused(
                    f"{self.name} is set to mode controller but is not adopted; nothing was "
                    "changed. Run again with confirm_mode_change=true to: " + "; ".join(steps))
            r["changes"] = steps
            r["status"] = "differs"
            if not self.p["controller"].get("inform_url"):
                raise Refused(f"network_devices.{self.name}.controller_address is required to adopt: "
                              "the address the switch reaches the controller on; nothing was changed")
            r["refused"] = self.adoption_refusals(want, networks)
            if r["refused"]:
                raise Refused("refusing to adopt, nothing was changed: " + "; ".join(r["refused"]))
            if o.mode != "apply":
                return
            self.set_default_vlan(1)
            self.adopt(want, networks, device)
            adopted_dev = self.find()
            mac = adopted_dev["mac"]
        state = self.read(mac, want)
        found = model.diff(want, state)
        r["refused"] = []
        if state["mgmt_vlan"] != want["management"]["vlan"]:
            r["refused"].append(f"management VLAN {state['mgmt_vlan']} is not the VLAN of "
                                f"{self.name}'s address ({want['management']['vlan']})")
        if state["address"] and state["address"] != self.device["address"]:
            r["refused"].append("the controller owns a different management address")
        # The same guard as a standalone apply: a port that carries the management VLAN keeps
        # it, tagged as it is, and its PVID. Runs before any write.
        r["refused"] += [m for m in model.guard([c for c in found if c["section"] == "ports"],
                                                want, state) if m not in r["refused"]]
        if r["refused"]:
            raise Refused("refusing: the controller's settings for the switch differ on its "
                          "management path, which the job never changes: "
                          + "; ".join(r["refused"]))
        changes = [c for c in found if c["section"] != "management"]
        r["changes"] = r["changes"] or [c["describe"] for c in changes]
        if changes and r["status"] == "unchanged":
            r["status"] = "differs"
        if o.mode == "apply" and changes:
            self.apply_settings(mac, want, changes, networks)
            left = [c["describe"] for c in model.diff(want, self.read(mac, want))
                    if c["section"] != "management"]
            if left:
                raise Failed("the controller still differs after the change: " + "; ".join(left))
            r["status"] = "applied"

    def read(self, mac, want):
        """The controller's state for the switch, limited to the ports the entry declares."""
        state = controller_state(self.api, self.site, mac,
                                 self.api.rows(f"/sites/{self.site}/setting/lan/networks"))
        state["ports"] = {n: state["ports"][port_number(n)] for n in want["ports"]
                          if port_number(n) in state["ports"]}
        for name, desired in want["ports"].items():
            have = state["ports"].get(name)
            if have and desired["owns_member"] and desired["pvid"] is None:
                # An omitted PVID retains the native VLAN; it is always implicitly untagged.
                if have["pvid"] not in desired["member"]:
                    have["member"].pop(have["pvid"], None)
        return state

    def ids(self, networks):
        return {n["vlan"]: n["id"] for n in networks}

    def ensure_networks(self, want, networks):
        have = self.ids(self.api.rows(f"/sites/{self.site}/setting/lan/networks"))
        for vlan in self.vlans_needed(want):
            if vlan not in have:
                self.api.call("POST", f"/sites/{self.site}/setting/lan/networks",
                              {"name": f"homelab-vlan-{vlan}", "purpose": "vlan", "vlan": vlan,
                               "vlanType": 0, "application": 0, "igmpSnoopEnable": False,
                               "dhcpL2RelayEnable": False})
        return self.api.rows(f"/sites/{self.site}/setting/lan/networks")

    def adopt_device(self, mac):
        """A prepared switch or AP holds the device login, separate from the controller login."""
        self.api.call("POST", f"/sites/{self.site}/cmd/devices/adopt",
                      {"mac": mac, "username": os.environ.get("OMADA_USER", ""),
                       "password": os.environ.get("OMADA_PASSWORD", "")})

    def adopt(self, want, networks, pending):
        networks = self.ensure_networks(want, networks)
        url = self.p["controller"]["inform_url"]
        if not pending:
            self.omada("inform", "--inform-url", url)
            try:
                pending = self.wait(f"{self.name} appearing on the controller", self.find)
            except Failed as exc:
                try:
                    output = self.omada("controller-status")["controller_output"]
                except Failed as diagnostic:
                    output = f"unavailable: {diagnostic}"
                raise Failed(f"{exc}; show controller:\n{output}") from exc
        self.adopt_device(pending["mac"])
        self.wait(f"{self.name} connecting to the controller",
                  lambda: is_connected(self.find()))
        self.complete_adoption(pending["mac"], want, networks)
        self.result["notes"].append(f"{self.name} adopted by the controller")

    def complete_adoption(self, mac, want, networks):
        """Move the adopted switch's management to the management VLAN, then set its ports."""
        vlan = want["management"]["vlan"]
        self.set_default_vlan(vlan)
        self.wait(f"{self.name} answering the controller on VLAN {vlan}",
                  lambda: is_connected(self.find()))
        state = self.read(mac, want)
        if state["mgmt_vlan"] != vlan:
            raise Failed(f"{self.name} adopted, but its management VLAN is {state['mgmt_vlan']}, "
                         f"not {vlan}. No switch settings or ports were written.")
        self.management_address(mac, want)
        changes = [c for c in model.diff(want, state) if c["section"] != "management"]
        self.apply_settings(mac, want, changes, networks)
        self.result["status"] = "applied"

    def management_address(self, mac, want):
        """Give the adopted switch's management interface the entry's static address.

        A switch whose management interface did not already sit on the Default network's VLAN
        when adopted gets the controller's default addressing, DHCP with fallback
        192.168.0.1; on a network without DHCP the switch then drops off. Set before ports,
        while the switch still answers.
        """
        mgmt, path = want["management"], f"/sites/{self.site}/switches/{mac}/networks"
        row = next((n for n in self.api.rows(path) if n.get("mvlan")), None)
        if row is None:
            raise Failed(f"the controller lists no management interface for {self.name}")
        target = {"mode": 0, "ip": mgmt["address"], "netmask": mgmt["mask"],
                  "gateway": mgmt["gateway"], "fallback": False}
        ip = row.get("ip") or {}
        if all(ip.get(k, False if k == "fallback" else None) == v for k, v in target.items()):
            return
        self.api.call("PATCH", f"{path}/{row['id']}", {"id": row["id"], "vlan": row["vlan"],
                                                        "mode": row.get("mode", 0), "mvlan": True,
                                                        "ip": target})
        self.result["notes"].append(f"{self.name}'s management interface set to the static "
                                    f"address {mgmt['address']}")
        self.wait(f"{self.name} answering the controller at {mgmt['address']}",
                  lambda: is_connected(self.find()))

    def apply_settings(self, mac, want, changes, networks):
        networks = self.ensure_networks(want, networks)
        ids = self.ids(networks)
        if any(c["section"] == "identity" for c in changes):
            self.api.call("PATCH", f"/sites/{self.site}/switches/{mac}", {"name": want["identity"]})
        state = controller_state(self.api, self.site, mac, networks)
        # Native-management ports come last, with the uplink's higher port number last.
        # Management VLAN has already been verified before these port writes.
        ordered = sorted(want["ports"].items(),
                         key=lambda item: (item[1]["pvid"] == want["management"]["vlan"],
                                           port_number(item[0])))
        for name, port in ordered:
            have = state["ports"].get(port_number(name))
            if have is None:
                raise Refused(f"the controller reports no port {name}")
            if not any(c.get("port") == name for c in changes):
                continue
            raw = state["raw_ports"][port_number(name)]
            vlan = omada_ctl_ports.vlan_payload(raw, port, have, ids)
            profile = omada_ctl_ports.profile_id(self, raw, vlan)
            payload = omada_ctl_ports.payload(raw, port, have, ids, profile)
            self.api.call("PATCH", f"/sites/{self.site}/switches/{mac}/ports/{port_number(name)}",
                          payload)

    # -- mode standalone ----------------------------------------------------------------
    def leave_controller(self, device):
        r, o = self.result, self.opts
        steps = steps_to_standalone(self.name, self.device["address"],
                                    self.p["controller"].get("name", "controller"))
        r["changes"], r["status"] = steps, "differs"
        if not self.confirm:
            raise Refused(
                f"{self.name} is set to mode standalone but controller "
                f"{self.p['controller'].get('name', '')} manages it; nothing was changed. Run "
                "again with confirm_mode_change=true to: " + "; ".join(steps))
        if o.mode != "apply":
            r["then"] = "none"
            return
        self.api.call("POST", f"/sites/{self.site}/cmd/devices/{device['mac']}/forget", {})
        reach = self.rejoin_probe()
        if not reach:
            raise Failed(
                f"{self.name} did not answer at {self.device['address']} with the runner's login "
                f"within rejoin_seconds ({self.rejoin}); it is at factory defaults. Set it up "
                "again as 'The network first' in README.md says, then run the job in apply")
        r["status"], r["then"] = "applied", "standalone"
        r["notes"].append(f"{self.name} forgotten on the controller and reachable again")

    def rejoin_probe(self):
        deadline = time.monotonic() + self.rejoin
        while True:
            if self.omada("reach").get("status") == "reachable":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(5, max(0.1, deadline - time.monotonic())))

    def go(self):
        r, mode = self.result, self.device.get("mode", "standalone")
        if self.device.get("managed") is not True:
            raise Refused(f"network device {self.name} is not managed; nothing was read or changed")
        ctl = self.p.get("controller")
        if mode == "standalone" and not ctl:
            r["then"] = "standalone"
            return r
        if not ctl:
            raise Refused(f"network_devices.{self.name}.controller is required in mode controller")
        self.connect()
        device = self.find()
        adopted = bool(device) and not is_pending(device)
        if self.device.get("type") == "ap":
            if mode == "standalone":
                if adopted:
                    ap.leave_controller(self, device)
                else:
                    r["then"] = "standalone"
            else:
                ap.controller_mode(self, device)
            return r
        if mode == "standalone":
            if adopted:
                self.leave_controller(device)
            else:
                r["then"] = "standalone"
            return r
        self.controller_mode(device, self.desired())
        return r


def by_id(networks):
    return {n["id"]: n["vlan"] for n in networks}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply"])
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--runner-address", default="")
    parser.add_argument("--ssh", default="ssh")
    opts = parser.parse_args()
    run = Run(opts, json.load(sys.stdin))
    try:
        run.go()
        code = 0
    except (Refused, model.ConfigError) as exc:
        run.result["error"], code = str(exc), 3
    except (Failed, OSError, ValueError, KeyError) as exc:
        run.result["error"], code = f"{type(exc).__name__}: {exc}", 2
    for secret in (os.environ.get("OMADA_CTL_PASSWORD"), os.environ.get("OMADA_PASSWORD"),
                   *(o.get("password") for o in run.p.get("other_controllers") or [])):
        if secret:
            run.result = json.loads(json.dumps(run.result).replace(secret, "***"))
    print(json.dumps(run.result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
