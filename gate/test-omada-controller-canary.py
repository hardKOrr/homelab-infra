#!/usr/bin/env python3
"""Check the Omada Controller canary helper against a fake controller API.

Guards against: a drill canary that reports success when its read or write request failed.
"""
import importlib.util
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "omada_setup", ROOT / "ansible/roles/omada-controller/files/omada-controller-setup.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

STATE = {"name": "omada-lab", "read": (200, 0), "write": (200, 0)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, code, result=None):
        body = json.dumps({"errorCode": code, "result": result or {}}).encode()
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        status, code = STATE["read"]
        self.reply(status, code, {"general": {"name": STATE["name"], "timeZone": "UTC"}})

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        status, code = STATE["write"]
        if status == 200 and code == 0:
            STATE["name"] = body["general"]["name"]
        self.reply(status, code)


server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
api = f"http://127.0.0.1:{server.server_port}"
os.environ["OMADA_NAME"] = "omada-lab"


def run(action, **state):
    STATE.update({"read": (200, 0), "write": (200, 0), **state})
    return mod.canary(api, action, "canary")


assert run("fresh", name="omada-lab") == 0
assert run("create") == 0 and STATE["name"] == "canary"
assert run("verify") == 0
assert run("fresh") == 1
assert run("fresh", read=(500, 0)) == 1, "an HTTP error must not read as a fresh install"
assert run("fresh", read=(200, -1)) == 1, "an API error must not read as a fresh install"
assert run("create", name="omada-lab", write=(200, -1)) == 1 and STATE["name"] == "omada-lab"
assert run("delete", name="canary", write=(500, 0)) == 1 and STATE["name"] == "canary"
assert run("delete", write=(200, -1)) == 1 and STATE["name"] == "canary"
assert run("delete") == 0 and STATE["name"] == "omada-lab"
assert run("verify") == 1
print("omada controller canary: ok")
