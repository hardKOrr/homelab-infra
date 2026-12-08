#!/usr/bin/env python3
"""A fake SMLIGHT SLZB-MR3U HTTP API and vendor catalog, for gate/test-network-slzb.py.

Serve it in a thread: `Fake(state).start()` returns the port. The state is a dict:
  version, ip, dhcp, radios [{type, hw, version}], log (every request path), login
  (None, or "user:password" that every request must present as HTTP basic auth).
Endpoints (the ones roles/network-slzb/files/slzb.py uses): /ha_info, /api2?action=0&page=2
(values in the respValuesArr header), action=8 (SLZB-OS update from the link's version),
action=16 (radio mode, applied on reboot), action=6 (flash a radio), action=4&cmd=3 (reboot),
and /catalog for both vendor catalogs.
"""

import base64
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer


class Fake:
    def __init__(self, state):
        self.state = state
        self.state.setdefault("log", [])
        self.state.setdefault("pending", {})
        self.state.setdefault("login", None)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body="", headers=None, code=200):
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body.encode())

            def handle_any(self):
                st = fake.state
                st["log"].append(f"{self.command} {self.path}")
                if st["login"]:
                    token = base64.b64encode(st["login"].encode()).decode()
                    if self.headers.get("Authorization") != f"Basic {token}":
                        return self.reply(code=401)
                url = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                if self.command == "POST":
                    length = int(self.headers.get("Content-Length") or 0)
                    q.update(dict(urllib.parse.parse_qsl(self.rfile.read(length).decode())))
                if url.path == "/ha_info":
                    radios = [{"chip_index": i, "zb_hw": r["hw"], "zb_version": r["version"],
                               "zb_type": r["type"]} for i, r in enumerate(st["radios"])]
                    return self.reply(json.dumps({"Info": {
                        "sw_version": st["version"], "device_ip": st["ip"], "radios": radios}}))
                if url.path == "/catalog":
                    if q.get("type") == "ESPs3":
                        return self.reply(json.dumps({"fw": [
                            {"ver": "v3.4.7", "dev": False, "link": "fake://slzb-os-u-v3.4.7"},
                            {"ver": "v3.3.5.dev1", "dev": True, "link": "fake://slzb-os-u-v3.3.5.dev1"}]}))
                    return self.reply(json.dumps([
                        {"type": "2", "prod": True, "rev": "20260304", "baud": 460800,
                         "link": "fake://thread"},
                        {"type": "0", "prod": True, "rev": "20251122", "baud": 115200,
                         "link": "fake://coordinator"},
                        {"type": "1", "prod": True, "rev": "20251122", "baud": 115200,
                         "link": "fake://router"}]))
                if url.path == "/api2":
                    action = q.get("action")
                    if action == "0" and q.get("page") == "2":
                        return self.reply(headers={"respValuesArr": json.dumps(
                            {"dhcpE": "true" if st["dhcp"] else "false"})})
                    if action == "8":
                        st["version"] = re.search(r"(v[\d.]+(?:\.dev\d+)?)$", q["fwUrl"]).group(1)  # the OTA reboots by itself
                        return self.reply("ok")
                    if action == "16":
                        st["pending"][f"radio{q['idx']}"] = int(q["mode"])
                        return self.reply("ok")
                    if action == "6":
                        st["radios"][int(q["zbChipIdx"])]["type"] = int(q["fwType"])
                        return self.reply("ok")
                    if action == "4" and q.get("cmd") == "3":
                        for k, v in st.pop("pending", {}).items():
                            if k == "version":
                                st["version"] = v
                            else:
                                st["radios"][int(k[5:])]["type"] = v
                        st["pending"] = {}
                        return self.reply("ok")
                self.reply("not found", code=404)

            do_GET = do_POST = handle_any

        self.server = HTTPServer(("127.0.0.1", 0), Handler)

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
