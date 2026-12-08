#!/usr/bin/env python3
"""Check or apply an SMLIGHT SLZB-MR3U coordinator's declared settings over its HTTP API.

Usage:
  slzb.py plan  [--catalog-url URL] < device.json
  slzb.py apply [--catalog-url URL] < device.json

device.json is {"name", "device": network_devices.<name>, "networks": networks:,
"default_firmware": "vX.Y.Z"}. The login, when the coordinator asks for one, is SLZB_USER and
SLZB_PASSWORD in the environment (neither is printed). Prints one JSON object: changes,
refused, status, notes; exit 0 on success, 3 when a change is refused, 2 on any other failure.

The API is the one SLZB-OS's own web UI uses (read from its page scripts): /ha_info for the
state, /api2?action=0&page=N for a page's values (the `respValuesArr` header), action=8 for
an SLZB-OS update from the vendor catalog, action=16 to change a Thread-capable radio's mode,
action=6 to flash a radio, and cmd=3 to reboot. plan reads only. apply changes the firmware
first and each radio next, waiting for the coordinator to answer again after each reboot.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import slzb_model as model

CATALOG = "https://updates.smlight.tech/services/api/slzb-06x-ota.php"
DEVICE_ID = 23  # SLZB-MR3U in the vendor catalog
REBOOT_SECONDS = 600
POLL_SECONDS = float(os.environ.get("SLZB_POLL_SECONDS", "5"))  # the gate shortens it


class DeviceError(Exception):
    pass


class Api:
    def __init__(self, host: str, port: int, user: str, password: str, secrets: list):
        self.base = f"http://{host}:{port}"
        self.auth = None
        if user:
            token = base64.b64encode(f"{user}:{password}".encode()).decode()
            self.auth = f"Basic {token}"
            secrets.extend([password, token])
        self.secrets = [s for s in secrets if s]

    def _open(self, path: str, data: dict | None = None, timeout: int = 20):
        req = urllib.request.Request(self.base + path, headers={"Accept": "*/*"})
        if self.auth:
            req.add_header("Authorization", self.auth)
        if data is not None:
            req.data = urllib.parse.urlencode(data).encode()
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise DeviceError("the coordinator refused the login (HTTP 401): store "
                                  "username and password in its Vaultwarden item")
            raise DeviceError(f"{path.split('?')[0]} answered HTTP {exc.code}")
        except (urllib.error.URLError, OSError) as exc:
            raise DeviceError(f"cannot reach the coordinator at {self.base}: {exc}")

    def get(self, path: str) -> str:
        with self._open(path) as resp:
            return resp.read().decode("utf-8", "replace")

    def post(self, path: str, data: dict) -> str:
        with self._open(path, data) as resp:
            return resp.read().decode("utf-8", "replace")

    def info(self) -> dict:
        return json.loads(self.get("/ha_info"))["Info"]

    def page(self, number: int) -> dict:
        with self._open(f"/api2?action=0&page={number}") as resp:
            return json.loads(resp.headers.get("respValuesArr") or "{}")

    def state(self) -> dict:
        return model.parse_state(self.info(), self.page(2))

    def wait_back(self, check, seconds: int = REBOOT_SECONDS) -> dict:
        """Wait for the coordinator to answer after a reboot until check(state) is true."""
        deadline = time.monotonic() + seconds
        time.sleep(POLL_SECONDS)
        last = "no answer"
        while time.monotonic() < deadline:
            try:
                state = self.state()
                if check(state):
                    return state
                last = f"version {state['version']}, radios {[r['type'] for r in state['radios']]}"
            except (DeviceError, ValueError, KeyError) as exc:
                last = str(exc)
            time.sleep(POLL_SECONDS)
        raise DeviceError(f"the coordinator did not come back as declared within {seconds}s ({last})")


def catalog(url: str, query: dict) -> list:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(query)}", timeout=30) as resp:
        return json.loads(resp.read().decode())


def os_update(api: Api, want: dict, url: str) -> None:
    items = catalog(url, {"type": "ESPs3"}).get("fw", [])
    found = [i for i in items if model.same_version(str(i.get("ver", "")), want["firmware"])]
    if not found:
        raise DeviceError(f"SLZB-OS {want['firmware']} is not in the vendor catalog")
    api.get("/api2?action=8&" + urllib.parse.urlencode({"fwUrl": found[0]["link"]}))
    api.wait_back(lambda s: model.same_version(s["version"], want["firmware"]))


def set_radio(api: Api, change: dict, url: str) -> None:
    idx, mode = change["idx"], change["mode"]
    radio = api.state()["radios"][idx]
    if mode == model.ZB_TYPES["otbr"] and model.thread_ready(radio):
        api.post("/api2?action=16", {"idx": idx, "mode": mode, "ch": 0})
    else:
        want_type = model.ZB_TYPES["thread"] if mode == model.ZB_TYPES["otbr"] else mode
        items = [i for i in catalog(url, {"type": "ZB", "format": "slzb", "device": DEVICE_ID,
                                          "idx": idx, "ch": 0})
                 if str(i.get("type")) == str(want_type) and i.get("prod")]
        if mode == model.ZB_TYPES["otbr"]:
            items = [i for i in items if int(i.get("rev", 0)) >= model.OTBR_MIN_CC_VERSION]
        if not items:
            raise DeviceError(f"no production firmware for radio {idx} mode {mode} in the catalog")
        item = items[0]
        api.get("/api2?action=6&" + urllib.parse.urlencode({
            "zbChipIdx": idx, "fwUrl": item["link"], "fwVer": item["rev"], "fwType": mode,
            "baud": item.get("baud", 0), "fwCh": 0, "eraseNVM": 0}))
        # The radio's firmware is written asynchronously; its reported mode changes when done.
        api.wait_back(lambda s: s["radios"][idx]["type"] == mode)
    api.get("/api2?action=4&cmd=3")
    api.wait_back(lambda s: s["radios"][idx]["type"] == mode)


def run(opts, result: dict) -> None:
    req = json.load(sys.stdin)
    device = req["device"]
    want = model.compile_desired(device, req.get("networks") or {}, req["default_firmware"])
    secrets: list = []
    api = Api(device["address"], int(device.get("http_port") or 80),
              os.environ.get("SLZB_USER", ""), os.environ.get("SLZB_PASSWORD", ""), secrets)
    state = api.state()
    changes = model.diff(want, state)
    result["notes"].append(f"firmware: installed {state['version']}, pinned {want['firmware']}")
    result["changes"] = [c["describe"] for c in changes]
    result["refused"] = [c["describe"] for c in changes if c.get("refuse")]
    if not changes:
        return
    result["status"] = "differs"
    if result["refused"]:
        raise PermissionError("refusing: " + "; ".join(result["refused"]))
    if opts.mode != "apply":
        return
    for change in (c for c in changes if c["section"] == "firmware"):
        os_update(api, want, opts.catalog_url)
    for change in (c for c in changes if c["section"] == "radio"):
        set_radio(api, change, opts.catalog_url)
    after = model.diff(want, api.state())
    if after:
        raise DeviceError("still differs after apply: " + "; ".join(c["describe"] for c in after))
    result["status"] = "applied"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply"])
    parser.add_argument("--catalog-url", default=CATALOG)
    opts = parser.parse_args()
    result = {"status": "matches", "changes": [], "refused": [], "notes": []}
    try:
        run(opts, result)
        code = 0
    except (PermissionError, model.ConfigError) as exc:
        result["error"], code = str(exc), 3
    except (DeviceError, OSError, ValueError, KeyError) as exc:
        result["error"], code = f"{type(exc).__name__}: {exc}", 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
