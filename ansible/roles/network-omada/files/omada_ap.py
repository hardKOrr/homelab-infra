#!/usr/bin/env python3
"""Check or apply a standalone TP-Link Omada EAP's name and SSIDs over its web interface.

Usage:
  omada_ap.py plan      < device.json
  omada_ap.py apply     < device.json
  omada_ap.py bootstrap < device.json     (first login: set the admin login, see below)

device.json is {"name", "device": network_devices.<name>, "networks": networks:,
"passphrases": {SSID name: passphrase}}; bootstrap takes {"device": {"address", "http_port"},
"login": {"username", "password"}}. The AP's login is OMADA_USER and OMADA_PASSWORD in the
environment (never printed). Prints one JSON object: changes, refused, status, notes; exit 0
on success, 3 when the entry or the AP's state is refused, 2 on any other failure.

The interface is the one the AP's standalone web UI uses: a JSON request to `/` logs in and
returns a session token, and every later request is a JSON POST to `/stok=<token>/ds`
({"method": get|set|add|delete, <section>: ...}). plan only reads. The management VLAN and
address are in no request this script builds, so no run can move the runner's path to the AP.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

import omada_ap_model as model

FACTORY_LOGIN = {"username": "admin", "password": "admin"}


class DeviceError(Exception):
    pass


class Ap:
    def __init__(self, host: str, port: int, secrets: list):
        self.base = f"http://{host}:{port}"
        self.token = ""
        self.secrets = secrets

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                reply = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise DeviceError(f"cannot talk to the AP at {self.base}: {type(exc).__name__}")
        if reply.get("error_code", 0) != 0:
            raise DeviceError(f"the AP refused {path.split('/')[-1] or 'login'}: "
                              f"error_code {reply.get('error_code')}")
        return reply

    def login(self, username: str, password: str) -> None:
        self.secrets.append(password)
        reply = self._post("/", {"method": "do", "login": {"username": username,
                                                           "password": password}})
        self.token = reply.get("stok", "")
        if not self.token:
            raise DeviceError("the AP gave no session token")

    def ds(self, body: dict) -> dict:
        return self._post(f"/stok={self.token}/ds", body)

    def read(self, with_ssids: bool = True) -> tuple[dict, dict]:
        """The device info and state; SSIDs are read only when the entry manages them."""
        info = self.ds({"method": "get", "device_info": {"name": "info"}})["device_info"]["info"]
        ssids = {}
        if with_ssids:
            ssids = self.ds({"method": "get", "wlan": {"table": "ssid"}}).get("wlan", {}).get("ssid", {})
        state = {"identity": info.get("device_name", ""),
                 "ssids": {n: {"vlan": int(s["vlan"]), "hidden": bool(s["hidden"]),
                               "bands": list(s["bands"]), "security": s["security"],
                               "passphrase": s.get("psk", "")} for n, s in ssids.items()}}
        return info, state

    def write(self, change: dict) -> None:
        """The only writes this script makes: the device name and SSID entries."""
        op = change["op"]
        if op == "name":
            self.ds({"method": "set", "device_info": {"info": {"device_name": change["value"]}}})
        elif op == "remove":
            self.ds({"method": "delete", "wlan": {"ssid": {change["name"]: {}}}})
        else:
            s = change["ssid"]
            self.ds({"method": "add" if op == "add" else "set",
                     "wlan": {"ssid": {change["name"]: {
                         "vlan": s["vlan"], "hidden": s["hidden"], "bands": s["bands"],
                         "security": s["security"], "psk": s["passphrase"]}}}})


def run(opts, result: dict) -> None:
    req = json.load(sys.stdin)
    device = req["device"]
    secrets: list = []
    ap = Ap(device["address"], int(device.get("http_port") or 80), secrets)
    if opts.mode == "bootstrap":
        return bootstrap(ap, req["login"], result)
    if (device.get("mode") or "standalone") == "controller":
        result["notes"].append("mode controller: the AP was neither read nor changed")
        return
    ap.login(os.environ.get("OMADA_USER", ""), os.environ.get("OMADA_PASSWORD", ""))
    managed = device.get("ssids") is not None
    info, state = ap.read(managed)
    if info.get("controller"):
        raise PermissionError("a controller manages this AP: forget it on that controller or "
                              "reset it to factory defaults, then run this again")
    ssids = req.get("passphrases") or {}
    want = model.compile_desired(device, req.get("networks") or {}, ssids,
                                 {"bands": info.get("bands") or ["2.4", "5"],
                                  "wpa3": bool(info.get("wpa3"))})
    changes = model.diff(want, state)
    result["changes"] = [c["describe"] for c in changes]
    if not changes:
        return
    result["status"] = "differs"
    if opts.mode != "apply":
        return
    if any(c["op"] in ("add", "set") and c["ssid"]["passphrase"] is None for c in changes):
        raise PermissionError("an SSID has no stored passphrase; the job generates and stores "
                              "it before applying")
    for change in sorted(changes, key=lambda c: c["op"] != "remove"):  # free names first
        ap.write(change)
    _, after = ap.read(managed)
    left = model.diff(want, after)
    if left:
        raise DeviceError("still differs after apply: " + "; ".join(c["describe"] for c in left))
    result["status"] = "applied"


def bootstrap(ap: Ap, login: dict, result: dict) -> None:
    """Set the factory admin login to the seed's. A different existing login is refused."""
    try:
        ap.login(login["username"], login["password"])
        result["notes"].append("the AP already has the seed login")
        return
    except DeviceError:
        pass
    try:
        ap.login(FACTORY_LOGIN["username"], FACTORY_LOGIN["password"])
    except DeviceError:
        raise PermissionError("the AP's login is neither the factory default nor the seed "
                              "file's; reset the AP or fix the seed, nothing was changed")
    ap.secrets.append(login["password"])
    ap.ds({"method": "set", "system": {"account": {"username": login["username"],
                                                    "password": login["password"]}}})
    ap.token = ""
    ap.login(login["username"], login["password"])
    result["status"] = "applied"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply", "bootstrap"])
    opts = parser.parse_args()
    result = {"status": "matches", "changes": [], "refused": [], "notes": []}
    try:
        run(opts, result)
        code = 0
    except (PermissionError, model.ConfigError) as exc:
        result["error"], code = str(exc), 3
        result["refused"] = [str(exc)]
    except (DeviceError, OSError, ValueError, KeyError) as exc:
        result["error"], code = f"{type(exc).__name__}: {exc}", 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
