#!/usr/bin/env python3
"""Check Home Assistant's network coordinator (`app.coordinator: network`).

Checks: the choice defaults to usb and records nothing; a network coordinator resolves the
SLZB entry, records its address and ports, opens only the serial port (and the border router
port with Thread) through the declared firewall egress, and attaches no USB device; a USB
mapping with it, an entry of another kind, Thread without an interface address, and Thread
on Kubernetes are refused; the interface step runs only for a network coordinator with
Thread; the setup client creates ZHA and the border router through a fake REST config flow,
creates the owner on a fresh instance, signs in on an existing one, changes nothing on a
second run and fails on a wrong login without printing the password.

Guards against: a USB device attached to a network-coordinator instance, a firewall opened
wider than the coordinator's ports, and integrations created again on every deploy.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "ansible/roles/home-assistant"
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
SETUP = ROLE / "files/coordinator-setup.py"
PASSWORD = "fake-owner-password-material"
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


ENTRY = {"kind": "slzb", "address": "192.0.2.140", "network": "iot", "thread": True}


def resolve(app, entry=ENTRY, method="docker"):
    """Run resolve-coordinator.yml and return (returncode, app_config.app, egress, output)."""
    out = Path(tempfile.mkdtemp()) / "out.json"
    play = [{"hosts": "localhost", "gather_facts": False, "connection": "local", "vars": {
        "homelabinfra_config": {"infrastructure": {"network_devices": {"zigbee": entry}}},
        "app_config": {"hosting": {"method": method}, "app": app, "firewall": {
            "egress": [{"name": "existing", "protocol": "TCP", "port": "1"}]}}},
        "tasks": [
            {"ansible.builtin.include_tasks": str(ROLE / "tasks/resolve-coordinator.yml")},
            {"ansible.builtin.copy": {"dest": str(out), "content":
             "{{ {'app': app_config.app, 'egress': app_config.firewall.egress} | to_json }}"}}]}]
    playbook = ROOT / f"ansible/playbooks/.gate-ha-network-{os.getpid()}.yml"
    try:
        playbook.write_text(yaml.safe_dump(play))
        proc = subprocess.run([str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
                              capture_output=True, text=True, timeout=300,
                              env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg")})
    finally:
        playbook.unlink(missing_ok=True)
    data = json.loads(out.read_text()) if out.exists() else {}
    return proc.returncode, data.get("app", {}), data.get("egress", []), proc.stdout + proc.stderr


NET = {"coordinator": "network", "coordinator_device": "zigbee", "usb_mapping": "",
       "coordinator_interface_address": "192.0.2.141"}

# usb is the default and records nothing.
code, app, egress, output = resolve({"usb_mapping": "ha-zigbee"})
check(code == 0 and "coordinator_address" not in app and len(egress) == 1, f"usb default: {output[-800:]}")

# A network coordinator records its address and opens only its ports.
code, app, egress, output = resolve(NET)
check(code == 0 and app["coordinator_address"] == "192.0.2.140" and app["coordinator_thread"] is True,
      f"network: {output[-800:]}")
ports = {e["name"]: (e["port"], e.get("destination")) for e in egress}
check(ports.get("ha-zigbee-coordinator") == ("6638", "192.0.2.140")
      and ports.get("ha-thread-border-router") == ("8080", "192.0.2.140") and len(egress) == 3,
      f"egress {egress}")
code, app, egress, output = resolve(NET, {**ENTRY, "thread": False, "serial_port": 7000})
check(code == 0 and [e["port"] for e in egress[1:]] == ["7000"], f"serial only: {egress}")

# Contradictions are refused.
for label, app_, entry_, method in (
        ("usb mapping", {**NET, "usb_mapping": "ha-zigbee"}, ENTRY, "docker"),
        ("wrong kind", NET, {**ENTRY, "kind": "omada"}, "docker"),
        ("no interface", {**NET, "coordinator_interface_address": ""}, ENTRY, "docker"),
        ("kubernetes thread", NET, ENTRY, "kubernetes"),
        ("unknown device", {**NET, "coordinator_device": "nope"}, ENTRY, "docker"),
        ("bad choice", {**NET, "coordinator": "wifi"}, ENTRY, "docker")):
    code, *_ = resolve(app_, entry_, method)
    check(code != 0, f"{label} was accepted")
code, app, egress, output = resolve(NET, {**ENTRY, "thread": False}, "kubernetes")
check(code == 0, f"kubernetes without thread: {output[-800:]}")

# The shared guest steps: the second interface only for a network coordinator with Thread.
provision = yaml.safe_load((ROLE / "tasks/deploy-provision.yml").read_text())[0]
step = next(t for t in provision["block"] if t["name"].endswith("Join the guest to the coordinator's network"))
check("network" in "".join(step["when"]) and "coordinator_thread" in "".join(step["when"]),
      f"interface step condition {step['when']}")
compose = (ROLE / "templates/docker-compose.yml.j2").read_text()
check("usb_mapping" in compose and "app.coordinator" not in compose, "compose binds the coordinator")


# The second-interface seam: the address must lie in the link's cidr (refused before any
# guest is touched), and every command on the guest runs on the node that holds it.
import re  # noqa: E402

seam = ROOT / "ansible/tasks/proxmox/attach-guest-network.yml"
tasks = yaml.safe_load(seam.read_text())
after = tasks[[t["name"] for t in tasks].index("Guest network | Read its configuration"):]
for t in after:
    if "delegate_to" in t:
        check(t["delegate_to"] == "{{ _gn_guest.node }}", f"{t['name']} runs on {t['delegate_to']}")
check(sum("delegate_to" in t for t in after) >= 5, "guest commands are not delegated to its node")
for address, ok in (("192.0.2.140", True), ("198.51.100.9", False)):
    play = [{"hosts": "localhost", "gather_facts": False, "connection": "local", "vars": {
        "homelabinfra_config": {"proxmox": {"node": "node-a"}, "networks": {
            "default": {"bridge": "vmbr0"}, "iot": {"cidr": "192.0.2.128/25", "vlan": 70}}},
        "guest_network_guest": "g", "guest_network_network": "iot", "guest_network_address": address},
        "tasks": [{"ansible.builtin.include_tasks": str(seam)}]}]
    playbook = ROOT / f"ansible/playbooks/.gate-ha-seam-{os.getpid()}.yml"
    try:
        playbook.write_text(yaml.safe_dump(play))
        proc = subprocess.run([str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
                              capture_output=True, text=True, timeout=300,
                              env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg")})
    finally:
        playbook.unlink(missing_ok=True)
    out = proc.stdout + proc.stderr
    if ok:
        check("needs networks.iot" not in out, "an address in the cidr was refused")
    else:
        check("needs networks.iot" in out and "Find the guest" not in out,
              f"an out-of-subnet address got past the assertion:\n{out[-600:]}")


class FakeHA:
    """Onboarding, auth and the ZHA and OTBR config flows, in memory."""

    def __init__(self, users=False):
        self.users, self.entries, self.log, self.flows = users, [], [], {}
        self.pending = True
        self.options_for = None
        self.ws_mode = "ok"
        ha = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, body, code=200):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def frame(self, message):
                data = json.dumps(message).encode()
                self.wfile.write(bytes([0x81, len(data)]) + data)
                self.wfile.flush()

            def read_frame(self):
                head = self.rfile.read(2)
                size, mask = head[1] & 0x7F, None
                mask = self.rfile.read(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))
                return json.loads(data.decode())

            def websocket(self):
                if ha.ws_mode == "drop_handshake":
                    return
                accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] +
                                          "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept.decode())
                self.end_headers()
                if ha.ws_mode == "drop_frame":
                    self.wfile.write(bytes([0x81, 40]) + b"{\"type\"")  # a frame cut short
                    self.wfile.flush()
                    return
                if ha.ws_mode == "close_frame":
                    self.wfile.write(bytes([0x88, 0]))
                    self.wfile.flush()
                    return
                self.frame({"type": "auth_required"})
                auth = self.read_frame()
                self.frame({"type": "auth_ok" if auth.get("access_token") == "tok" else "auth_invalid"})
                while True:
                    try:
                        msg = self.read_frame()
                    except (IndexError, ValueError):
                        return
                    result = {}
                    if msg["type"] == "http/config":
                        result = {"stable": {}, "pending": {} if ha.pending else None}
                    if msg["type"] == "http/config/promote":
                        ha.pending = False
                    self.frame({"id": msg["id"], "type": "result", "success": True, "result": result})

            def do_GET(self):
                ha.log.append("GET " + self.path)
                if self.path == "/api/websocket":
                    return self.websocket()
                if self.path == "/api/onboarding":
                    return self.send([{"step": "user", "done": ha.users}])
                if self.path == "/api/config/config_entries/entry":
                    return self.send(ha.entries)
                self.send({}, 404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode()
                ha.log.append("POST " + self.path)
                if self.path == "/auth/token":
                    return self.send({"access_token": "tok"})
                if self.path == "/api/onboarding/users":
                    ha.users = True
                    return self.send({"auth_code": "c"})
                if self.path == "/auth/login_flow":
                    return self.send({"flow_id": "login"})
                if self.path == "/auth/login_flow/login":
                    ok = json.loads(raw)["password"] == PASSWORD
                    return self.send({"type": "create_entry", "result": "c"} if ok
                                     else {"type": "form", "errors": {"base": "invalid_auth"}})
                if self.headers.get("Authorization") != "Bearer tok":
                    return self.send({}, 401)
                if self.path.endswith("/reload"):
                    return self.send({"require_restart": False})
                if self.path.startswith("/api/config/config_entries/options/flow"):
                    if self.path.endswith("/flow"):
                        ha.options_for = json.loads(raw)["handler"]
                        return self.send({"type": "menu", "flow_id": "opt",
                                          "step_id": "prompt_migrate_or_reconfigure",
                                          "menu_options": ["intent_reconfigure", "intent_migrate"]})
                    if json.loads(raw).get("next_step_id") != "intent_reconfigure":
                        return self.send({"type": "abort", "reason": "wrong menu answer"})
                    for e in ha.entries:
                        if e.get("entry_id") == ha.options_for:
                            e["state"] = "loaded"
                    return self.send({"type": "create_entry"})
                if self.path == "/api/config/config_entries/flow":
                    handler = json.loads(raw)["handler"]
                    ha.flows[handler] = 0
                    return self.send(ha.step(handler, None))
                handler = self.path.rsplit("/", 1)[1]
                return self.send(ha.step(handler, json.loads(raw)))

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def step(self, handler, body):
        n = self.flows[handler]
        self.flows[handler] = n + 1
        form = lambda sid, names: {"type": "form", "flow_id": handler, "step_id": sid,
                                   "data_schema": [{"name": x, "required": True} for x in names]}
        if handler == "otbr":
            if n == 0:
                return form("user", ["url"])
            self.entries.append({"domain": "otbr", "state": "loaded", "url": body["url"]})
            return {"type": "create_entry"}
        if n == 0:
            return form("choose_serial_port", ["path"])
        if n == 1:
            step = form("manual_pick_radio_type", ["radio_type"])
            step["data_schema"][0]["options"] = [["EZSP = Silicon Labs EmberZNet"] * 2,
                                                 ["ZNP = Texas Instruments Z-Stack"] * 2]
            return step
        if n == 2:
            if not body["radio_type"].startswith("EZSP = "):
                return {"type": "form", "flow_id": handler, "step_id": "manual_pick_radio_type",
                        "errors": {"radio_type": "value must be one of the options"}}
            return form("manual_port_config", ["path", "baudrate", "flow_control"])
        if n == 3:
            self.port = body["path"]
            return {"type": "menu", "flow_id": handler, "step_id": "choose_formation_strategy",
                    "menu_options": ["form_new_network", "reuse_settings"]}
        self.entries.append({"domain": "zha", "state": "loaded", "path": self.port, "entry_id": "zha1"})
        return {"type": "create_entry"}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def setup(ha, password=PASSWORD, thread=True):
    proc = subprocess.run([sys.executable, "-I", str(SETUP)], capture_output=True, text=True,
                          timeout=60, input=json.dumps({
                              "username": "homelab-infra", "password": password,
                              "zha_path": "socket://192.0.2.140:6638",
                              "otbr_url": "http://192.0.2.140:8080" if thread else "",
                              "base": ha.base, "poll_seconds": 0.05}))
    check(password not in proc.stdout + proc.stderr, "the password reached the client's output")
    return json.loads(proc.stdout.strip().splitlines()[-1])


ha = FakeHA(users=False)
first = setup(ha)
check("http config promoted" in first["notes"] and not ha.pending, "a pending http config was promoted")
check(first.get("entries") == {"zha": "loaded", "otbr": "loaded"} and first["onboarded_by_us"],
      f"fresh instance: {first}")
check([e["path"] for e in ha.entries if e["domain"] == "zha"] == ["socket://192.0.2.140:6638"],
      f"zha entry {ha.entries}")
check(next(e for e in ha.entries if e["domain"] == "otbr")["url"] == "http://192.0.2.140:8080", "otbr url")
ha.log.clear()
second = setup(ha)
check(second.get("entries") == {"zha": "loaded", "otbr": "loaded"} and not second["notes"]
      and not second["onboarded_by_us"] and len(ha.entries) == 2, f"second run: {second}")
check(not [l for l in ha.log if "flow" in l and "login" not in l], f"second run flowed {ha.log}")
wrong = setup(ha, password="wrong-password")
check("refused the login" in wrong.get("error", ""), f"wrong login: {wrong}")
ha.entries[0 if ha.entries[0]["domain"] == "zha" else 1]["state"] = "setup_error"
repaired = setup(ha)
check(repaired.get("entries") == {"zha": "loaded", "otbr": "loaded"}
      and ha.options_for == "zha1" and "zha restored from its stored backup" in repaired["notes"],
      f"a ZHA entry in setup_error is repaired through its options flow: {repaired}")
for mode in ("drop_handshake", "drop_frame", "close_frame"):
    ha.ws_mode = mode
    try:
        gone = setup(ha)
    except subprocess.TimeoutExpired:
        gone = {"error": "hung"}
    check("closed the websocket" in gone.get("error", "") or "refused" in gone.get("error", "") or "ConnectionError" in gone.get("error", ""),
          f"a websocket that {mode} is reported, not waited on: {gone}")
ha.stop()
only = FakeHA(users=True)
res = setup(only, thread=False)
check(res.get("entries") == {"zha": "loaded"} and not res["onboarded_by_us"]
      and [e["domain"] for e in only.entries] == ["zha"], f"existing instance: {res}")
only.stop()

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("home assistant network coordinator: ok")
