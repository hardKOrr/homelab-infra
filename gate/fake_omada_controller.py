#!/usr/bin/env python3
"""A fake Omada Controller web API for gate/test-network-omada-controller.py.

`FakeController(switch_state_file)` serves plain HTTP on a free local port in a thread
(`.url`). It answers /api/info, /<id>/api/v2/login and the site, network, device and switch
paths roles/network-omada/files/omada_ctl.py uses, and keeps its state in `.state`:
networks, site setting, devices, the switch's ports. It is linked to the fake switch
(gate/fake_omada.py) through that switch's state file: the switch is listed as Pending once
`controller inform-url` ran on it, adoption makes every runner login to it time out (an
adopted switch no longer takes the runner's key), and forgetting it makes it answer again
(never, with `stay_down=True`: it stays at factory defaults). The switch's management network
is the Default network, whose VLAN a PATCH changes (`ignore_default_vlan=True` accepts the
PATCH and keeps the VLAN). Adoption keeps the switch's static address only while Default is
VLAN 1 (never, with `import_address=False`). `.calls` logs every non-GET request.
"""

import copy
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

CID = "fakecontrollerid"
MAC = "AA-BB-CC-00-00-13"


class FakeController:
    def __init__(self, switch_file, address="192.0.2.13", password="pw", stay_down=False,
                 ignore_default_vlan=False, import_address=True):
        self.switch_file, self.address, self.password = switch_file, address, password
        self.stay_down, self.calls = stay_down, []
        self.ignore_default_vlan, self.import_address = ignore_default_vlan, import_address
        self.state = {
            # The built-in Default network as 6.3 returns it (no IPv6 block in the GET).
            "networks": [{"id": "n1", "name": "Default", "vlan": 1, "purpose": "interface",
                          "interfaceIds": [], "vlanType": 0, "application": 0,
                          "isolation": False, "allLan": True, "igmpSnoopEnable": False,
                          "gatewaySubnet": "192.168.0.1/24", "dhcpSettings": {"enable": True},
                          "origName": "Default", "resource": 0}],
            "setting": {},
            "profiles": [{"id": "all", "name": "All", "vlanConfigEnable": False}],
            "adopted": False, "others": [],
            # The switch's VLAN interfaces as 6.3 lists them after adoption: the management one
            # on the Default network with the controller's default addressing.
            "interfaces": [{"id": "if1", "vlan": 1, "mvlan": True,
                            "ip": {"mode": 1, "fallback": True, "fallbackIp": "192.168.0.1",
                                   "fallbackMask": "255.255.255.0"}}],
            "switch": {"name": "TL-SG2210XMP-M2",
                       "mvlanNetworkId": "n1",
                       "ipSetting": {"vlan": 99, "ip": address, "mask": "255.255.255.0",
                                     "gateway": "192.0.2.1"},
                       "ports": [{"port": n, "name": f"Port {n}", "profileId": "all",
                                  "profileOverrideEnable": False, "profileVlanOverrideEnable": False,
                                  "flowControlEnable": True, "fecMode": 0,
                                  "nativeNetworkId": "n1", "tagNetworkIds": [],
                                  "untagNetworkIds": [], "poe": 1} for n in range(1, 11)]},
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, result=None, code=0, status=200):
                body = json.dumps({"errorCode": code, "result": result}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                path = self.path.split("?")[0]
                if path == "/api/info":
                    return self.reply({"omadacId": CID, "configured": True})
                prefix = f"/{CID}/api/v2"
                if not path.startswith(prefix):
                    return self.reply(code=-1, status=404)
                path = path[len(prefix):]
                if path == "/login":
                    ok = body.get("password") == outer.password
                    return self.reply({"token": "csrf"} if ok else None, 0 if ok else -30109)
                if self.headers.get("Csrf-Token") != "csrf":
                    return self.reply(code=-1, status=401)
                if method != "GET":
                    outer.calls.append((method, path, body))
                code, result = outer.route(method, path, body)
                return self.reply(result, code)

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_PUT(self):
                self.handle_any("PUT")

            def do_PATCH(self):
                self.handle_any("PATCH")

            def do_DELETE(self):
                self.handle_any("DELETE")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def switch(self):
        with open(self.switch_file) as handle:
            return json.load(handle)

    def set_switch(self, **values):
        data = self.switch()
        data.update(values)
        with open(self.switch_file, "w") as handle:
            json.dump(data, handle)

    def device(self):
        informed = bool(self.switch().get("inform")) and not self.state.get("hide_pending")
        if not (self.state["adopted"] or informed):
            return None
        return {"mac": MAC, "ip": self.address, "name": self.state["switch"]["name"],
                "statusCategory": 1 if self.state["adopted"] else 2,
                "status": 1 if self.state["adopted"] else 20}

    def route(self, method, path, body):
        s = self.state
        if path == "/sites":
            return 0, {"data": [{"id": "s1", "name": "Default"}]}
        base = "/sites/s1"
        if path == base + "/setting/lan/networks":
            if method == "POST":
                s["networks"].append({"id": f"n{len(s['networks']) + 1}", "name": body["name"],
                                      "vlan": body["vlan"]})
                return 0, None
            return 0, {"data": s["networks"]}
        match = re.fullmatch(base + "/setting/lan/networks/(\\w+)", path)
        if match and method == "PATCH":
            # The rejections controller 6.3.0.112 gave for an incomplete Default network body.
            network = next(n for n in s["networks"] if n["id"] == match[1])
            if body.get("igmpSnoopEnable") is None:
                return -1001, None
            if body.get("purpose") == "interface" and not body.get("gatewaySubnet"):
                return -35930, None
            if not (body.get("lanNetworkIpv6Config") or {}).get("proto"):
                return -1001, None
            if any(n["vlan"] == body.get("vlan") and n is not network for n in s["networks"]):
                return -1, None
            if not self.ignore_default_vlan:
                network["vlan"] = body["vlan"]
            network["lanNetworkIpv6Config"] = {"enable": 0}  # read back without its `proto`
            return 0, None
        profiles = base + "/setting/lan/profiles"
        if path == profiles:
            if method == "POST":
                record = {**body, "id": f"owned{len(s['profiles'])}"}
                s["profiles"].append(record)
                return 0, record
            return 0, {"data": s["profiles"]}
        if path.startswith(profiles + "/"):
            profile = next(p for p in s["profiles"] if p["id"] == path.rsplit("/", 1)[1])
            if method == "PATCH":
                profile.update(body)
            return 0, profile
        if path == base + "/setting":
            if method == "PATCH":
                s["setting"].update(body)
                return 0, None
            return 0, s["setting"]
        if path == base + "/devices":
            devices = [dict(d, statusCategory=1, status=1, ip=d["ip"]) for d in s["others"]]
            mine = self.device()
            return 0, {"data": devices + ([mine] if mine else [])}
        if path == f"{base}/cmd/devices/adopt" and body.get("mac") == MAC:
            if body.get("username") != "admin" or body.get("password") != "device-secret-pw":
                return -39003, None
            s["adopted"] = True
            self.set_switch(unreachable=True)
            # 6.3 keeps the switch's static VLAN 1 address only while Default is VLAN 1.
            if self.import_address and s["networks"][0]["vlan"] == 1:
                s["interfaces"][0]["ip"] = {"mode": 0, "ip": self.address,
                                            "netmask": "255.255.255.0", "gateway": "192.0.2.1",
                                            "fallback": False}
            return 0, None
        if path == f"{base}/cmd/devices/{MAC}/forget":
            s["adopted"] = False
            self.set_switch(inform=None, unreachable=self.stay_down)
            return 0, None
        if path == f"{base}/switches/{MAC}/config/services" and method == "PUT":
            # Observed on 6.3: accepted services PUT does not change management VLAN.
            return 0, None
        if path == f"{base}/switches/{MAC}":
            if not s["adopted"]:
                return -1, None
            if method == "PATCH":
                s["switch"].update(body)
                return 0, None
            # A fresh switch has no management VLAN of its own: it keeps the one it has.
            vlan = s["switch"]["ipSetting"]["vlan"]
            return 0, {**s["switch"], "ipSetting": {**s["switch"]["ipSetting"], "vlan": vlan}}
        if path == f"{base}/switches/{MAC}/networks" and method == "GET":
            return 0, {"data": s["interfaces"]}
        match = re.fullmatch(base + f"/switches/{MAC}/networks/(\\w+)", path)
        if match and method == "PATCH":
            row = next(r for r in s["interfaces"] if r["id"] == match[1])
            row["ip"] = copy.deepcopy(body["ip"])
            return 0, None
        if path == f"{base}/switches/{MAC}/ports" and method == "GET":
            return 0, s["switch"]["ports"]
        match = re.fullmatch(base + f"/switches/{MAC}/ports/(\\d+)", path)
        if match and method == "PATCH":
            port = s["switch"]["ports"][int(match[1]) - 1]
            profile = next((p for p in s["profiles"] if p["id"] == body.get("profileId")), {})
            if not profile.get("vlanConfigEnable") or not body.get("name"):
                return -1001, None
            if body.get("nativeNetworkId") in body.get("tagNetworkIds", []) + body.get("untagNetworkIds", []):
                return -1001, None
            if "fecMode" in body or "fecLinkPeerApplyEnable" in body:
                return -39950, None
            port.update(body)
            for key in ("nativeNetworkId", "networkTagsSetting", "tagNetworkIds", "untagNetworkIds"):
                if key in profile:
                    port[key] = copy.deepcopy(profile[key])
            port["untagNetworkIds"] = list(set(port.get("untagNetworkIds", []) + [port["nativeNetworkId"]]))
            return 0, None
        return -1, None
