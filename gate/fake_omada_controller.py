#!/usr/bin/env python3
"""A fake Omada Controller web API for gate/test-network-omada-controller.py.

`FakeController(switch_state_file)` serves plain HTTP on a free local port in a thread
(`.url`). It answers /api/info, /<id>/api/v2/login and the site, network, device and switch
paths roles/network-omada/files/omada_ctl.py uses, and keeps its state in `.state`:
networks, site setting, devices, the switch's ports. It is linked to the fake switch
(gate/fake_omada.py) through that switch's state file: the switch is listed as Pending once
`controller inform-url` ran on it, adoption makes every runner login to it time out (an
adopted switch no longer takes the runner's key), and forgetting it makes it answer again
(never, with `stay_down=True`: it stays at factory defaults). `.calls` logs every non-GET request.
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

CID = "fakecontrollerid"
MAC = "AA-BB-CC-00-00-13"


class FakeController:
    def __init__(self, switch_file, address="192.0.2.13", password="pw", stay_down=False):
        self.switch_file, self.address, self.password = switch_file, address, password
        self.stay_down, self.calls = stay_down, []
        self.state = {
            "networks": [{"id": "n1", "name": "Default", "vlan": 1}],
            "setting": {"mgmtVlan": {"networkId": "n1"}},
            "adopted": False, "others": [],
            "switch": {"name": "TL-SG2210XMP-M2",
                       "ipSetting": {"vlan": 1, "ip": address, "mask": "255.255.255.0",
                                     "gateway": "192.0.2.1"},
                       "ports": [{"port": n, "nativeNetworkId": "n1", "tagNetworkIds": [],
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
        informed = bool(self.switch().get("inform"))
        if not (self.state["adopted"] or informed):
            return None
        return {"mac": MAC, "ip": self.address, "name": self.state["switch"]["name"],
                "status": "Connected" if self.state["adopted"] else "Pending"}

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
        if path == base + "/setting":
            if method == "PATCH":
                s["setting"].update(body)
                return 0, None
            return 0, s["setting"]
        if path == base + "/devices":
            devices = [dict(d, status="Connected", ip=d["ip"]) for d in s["others"]]
            mine = self.device()
            return 0, {"data": devices + ([mine] if mine else [])}
        if path == f"{base}/cmd/devices/adopt" and body.get("mac") == MAC:
            s["adopted"] = True
            self.set_switch(unreachable=True)
            return 0, None
        if path == f"{base}/cmd/devices/{MAC}/forget":
            s["adopted"] = False
            self.set_switch(inform=None, unreachable=self.stay_down)
            return 0, None
        if path == f"{base}/switches/{MAC}":
            if not s["adopted"]:
                return -1, None
            if method == "PATCH":
                s["switch"]["name"] = body["name"]
                return 0, None
            # The controller pushes its site's management VLAN to an adopted switch.
            vlan = next(n["vlan"] for n in s["networks"]
                        if n["id"] == s["setting"]["mgmtVlan"]["networkId"])
            return 0, {**s["switch"], "ipSetting": {**s["switch"]["ipSetting"], "vlan": vlan}}
        match = re.fullmatch(base + f"/switches/{MAC}/ports/(\\d+)", path)
        if match and method == "PATCH":
            port = s["switch"]["ports"][int(match[1]) - 1]
            port.update(body)
            return 0, None
        return -1, None
