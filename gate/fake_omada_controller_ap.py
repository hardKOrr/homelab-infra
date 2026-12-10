#!/usr/bin/env python3
"""A fake Omada Controller that manages an EAP, for gate/test-network-omada-controller-ap.py.

`FakeApController(ap_state)` extends fake_omada_controller.FakeController with the AP paths
roles/network-omada/files/omada_ctl_ap.py uses: devices, eaps/<mac>, setting/wlans and its
ssids. It is linked to the fake AP (gate/fake_omada_ap.py) through that AP's state dict: the AP
is listed as Pending once `informUrl` was written to its controllerSetting page, adoption sets
the AP's `controller`, and forgetting it returns the AP to factory defaults (login admin/admin,
never answering with `stay_down=True`). `.state["ssids"]` holds the default WLAN group's SSIDs.
"""

import re

from fake_omada_controller import FakeController

APMAC = "AA-BB-CC-00-00-31"


class FakeApController(FakeController):
    def __init__(self, ap_state, address="192.0.2.31", name="EAP615-Wall-FF", **kwargs):
        super().__init__("/nonexistent", address=address, **kwargs)
        self.ap = ap_state
        self.state.update(ap_name=name, ssids=[], others=[])

    def device(self):
        if not (self.state["adopted"] or self.ap.get("inform")):
            return None
        return {"mac": APMAC, "ip": self.address, "name": self.state["ap_name"], "type": "ap",
                "status": "Connected" if self.state["adopted"] else "Pending"}

    def route(self, method, path, body):
        s = self.state
        base = "/sites/s1"
        if path == f"{base}/cmd/devices/adopt" and body.get("mac") == APMAC:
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
                s["ap_name"] = body["name"]
                return 0, None
            return 0, {"name": s["ap_name"], "ip": self.address, "wlanGroupId": "g1",
                       "radioSetting5g": {}}
        if path == f"{base}/setting/wlans":
            return 0, {"data": [{"id": "g1", "name": "Default"}]}
        if path == f"{base}/setting/wlans/g1/ssids" and method == "POST":
            s["ssids"].append({"id": f"w{len(s['ssids']) + 1}-{len(self.calls)}", **body})
            return 0, None
        if path == f"{base}/setting/wlans/g1/ssids":
            return 0, {"data": s["ssids"]}
        match = re.fullmatch(base + "/setting/wlans/g1/ssids/(.+)", path)
        if match:
            row = next((r for r in s["ssids"] if r["id"] == match[1]), None)
            if row is None:
                return -1, None
            if method == "DELETE":
                s["ssids"].remove(row)
            else:
                row.update(body)
            return 0, None
        return super().route(method, path, body)
