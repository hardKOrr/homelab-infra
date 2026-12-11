#!/usr/bin/env python3
"""A fake Omada Controller that manages an EAP, for gate/test-network-omada-controller-ap.py.

`FakeApController(ap_state)` extends fake_omada_controller.FakeController with the AP paths
roles/network-omada/files/omada_ctl_ap.py uses: devices, eaps/<mac>, setting/wlans and its
ssids. It is linked to the fake AP (gate/fake_omada_ap.py) through that AP's state dict: the AP
is listed as Pending once `controllerUrl` was written to its controllerSetting page, adoption sets
the AP's `controller`, and forgetting it returns the AP to factory defaults (login admin/admin,
never answering with `stay_down=True`). `.state["group_ssids"]` holds each WLAN group's SSIDs; the Default group has an unmanaged peer's SSID.
"""

import hashlib
import re

from fake_omada_controller import FakeController

APMAC = "AA-BB-CC-00-00-31"


class FakeApController(FakeController):
    def __init__(self, ap_state, address="192.0.2.31", name="EAP615-Wall-FF", **kwargs):
        super().__init__("/nonexistent", address=address, **kwargs)
        self.ap = ap_state
        self.state.update(ap_name=name, others=[], ap_group="g0",
                          groups=[{"id": "g0", "name": "Default"}],
                          group_ssids={"g0": [{"id": "peer1", "name": "Guest", "vlanId": 7}]})

    def device(self):
        if not (self.state["adopted"] or self.ap.get("inform")):
            return None
        return {"mac": APMAC, "ip": self.address, "name": self.state["ap_name"], "type": "ap",
                "statusCategory": 1 if self.state["adopted"] else 2,
                "status": 1 if self.state["adopted"] else 20}

    def route(self, method, path, body):
        s = self.state
        base = "/sites/s1"
        if path == f"{base}/cmd/devices/adopt" and body.get("mac") == APMAC:
            login = self.ap.get("login") or {}
            held = login.get("md5") or hashlib.md5(login.get("password", "").encode()).hexdigest().upper()
            if (body.get("username") != login.get("username")
                    or hashlib.md5(body.get("password", "").encode()).hexdigest().upper() != held):
                return -39003, None
            s["adopted"] = True
            self.ap["controller"] = "fake-controller"
            return 0, None
        if path == f"{base}/cmd/devices/{APMAC}/forget":
            s["adopted"] = False
            self.ap.update(inform="", controller="", factory=False, session="",
                           login={"username": "admin", "password": "admin"})
            if self.stay_down:
                self.ap["down"] = True
            return 0, None
        if path == f"{base}/eaps/{APMAC}":
            if not s["adopted"]:
                return -1, None
            if method == "PATCH":
                s["ap_name"] = body.get("name", s["ap_name"])
                s["ap_group"] = body.get("wlanId", s["ap_group"])
                return 0, None
            return 0, {"name": s["ap_name"], "ip": self.address, "wlanId": s["ap_group"],
                       "radioSetting5g": {}, **s.get("ap_mvlan", {})}
        if path == f"{base}/setting/wlans":
            if method == "POST":
                gid = f"g{len(s['groups'])}"
                s["groups"].append({"id": gid, "name": body["name"]})
                s["group_ssids"][gid] = []
                return 0, None
            return 0, {"data": s["groups"]}
        match = re.fullmatch(base + "/setting/wlans/(g\\d+)/ssids(?:/(.+))?", path)
        if match:
            rows = s["group_ssids"][match[1]]
            if method in ("POST", "PATCH") and any(
                    k not in body for k in ("rateLimit", "macFilterEnable", "wlanScheduleEnable")):
                return -1001, None  # the real controller names these as required
            if method == "POST":
                rows.append({"id": f"w{len(rows) + 1}-{len(self.calls)}", **body})
            elif method == "GET":
                return 0, {"data": rows}
            else:
                row = next((r for r in rows if r["id"] == match[2]), None)
                if row is None:
                    return -1, None
                if method == "DELETE":
                    rows.remove(row)
                else:
                    row.update(body)
            return 0, None
        return super().route(method, path, body)
