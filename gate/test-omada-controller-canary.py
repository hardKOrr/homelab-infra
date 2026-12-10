#!/usr/bin/env python3
"""Check the Omada Controller canary helper against a fake controller API.

Guards against: a drill canary that reports success when its list or delete request failed.
"""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "omada_setup", ROOT / "ansible/roles/omada-controller/files/omada-controller-setup.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

STATE = {"sites": [], "list": (200, 0), "delete": (200, 0)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, code, result=None):
        body = json.dumps({"errorCode": code, "result": result or {}}).encode()
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        status, code = STATE["list"]
        self.reply(status, code, {"data": STATE["sites"]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        STATE["sites"].append({"id": "1", "name": "canary"})
        self.reply(200, 0)

    def do_DELETE(self):
        status, code = STATE["delete"]
        if status == 200 and code == 0:
            STATE["sites"].clear()
        self.reply(status, code)


server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
api = f"http://127.0.0.1:{server.server_port}"


def run(action, **state):
    STATE.update({"list": (200, 0), "delete": (200, 0), **state})
    return mod.canary(api, action, "canary")


assert run("fresh", sites=[]) == 0
assert run("create", sites=[]) == 0 and STATE["sites"]
assert run("verify") == 0
assert run("fresh") == 1
assert run("fresh", list=(500, 0)) == 1, "an HTTP error must not read as an empty list"
assert run("fresh", list=(200, -1)) == 1, "an API error must not read as an empty list"
assert run("delete", delete=(500, 0)) == 1 and STATE["sites"]
assert run("delete", delete=(200, -1)) == 1 and STATE["sites"]
assert run("delete") == 0 and not STATE["sites"]
assert run("verify", sites=[]) == 1
print("omada controller canary: ok")
