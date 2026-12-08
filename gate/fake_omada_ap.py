#!/usr/bin/env python3
"""A fake standalone Omada EAP web interface, for gate/test-network-omada-ap.py.

`Fake(state).start()` returns the port. The state is a dict: login {"username", "password"},
device_name, bands, wpa3, controller (a non-empty string when a controller manages the AP),
mgmt {"vlan", "address"}, ssids {name: {vlan, hidden, bands, security, psk}}, writes (a log of
every changing request's section) and requests. The requests are the ones
roles/network-omada/files/omada_ap.py makes: POST / (login) and POST /stok=<token>/ds.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = "fake-session-token"


class Fake:
    def __init__(self, state):
        self.state = state
        for key, value in {"writes": [], "requests": [], "controller": "",
                           "mgmt": {"vlan": 10, "address": "192.0.2.50"}, "ssids": {},
                           "bands": ["2.4", "5"], "wpa3": True}.items():
            state.setdefault(key, value)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                st = fake.state
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                st["requests"].append(self.path)
                if self.path == "/":
                    login = body.get("login", {})
                    if login == {**st["login"]}:
                        return self.reply({"error_code": 0, "stok": TOKEN})
                    return self.reply({"error_code": -40401})
                if self.path != f"/stok={TOKEN}/ds":
                    return self.reply({"error_code": -40210})
                method = body.get("method")
                if method == "get":
                    if "device_info" in body:
                        return self.reply({"error_code": 0, "device_info": {"info": {
                            "device_name": st["device_name"], "bands": st["bands"],
                            "wpa3": st["wpa3"], "controller": st["controller"]}}})
                    st.setdefault("wlan_reads", []).append(1)
                    return self.reply({"error_code": 0, "wlan": {"ssid": {
                        n: dict(s) for n, s in st["ssids"].items()}}})
                section = [k for k in body if k != "method"][0]
                st["writes"].append(f"{method} {section}")
                if "device_info" in body:
                    st["device_name"] = body["device_info"]["info"]["device_name"]
                elif "wlan" in body:
                    for name, spec in body["wlan"]["ssid"].items():
                        if method == "delete":
                            st["ssids"].pop(name, None)
                        else:
                            st["ssids"][name] = dict(spec)
                elif "system" in body:
                    st["login"] = dict(body["system"]["account"])
                return self.reply({"error_code": 0})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
