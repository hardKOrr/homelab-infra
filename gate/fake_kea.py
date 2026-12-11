"""A fake OPNsense Kea DHCPv4 API for gate/test-opnsense-dhcp-reservation.py.

Serves the calls tasks/firewall/opnsense-dhcp-reservation.yml makes: dhcpv4/get, search_subnet,
search_reservation, add_subnet, set, add_reservation, del_reservation/<uuid> and
service/reconfigure, behind Basic auth. `state` holds enabled, interfaces (the router's
interface names, each selected or not), subnets and reservations; `calls` logs every request
as "METHOD path" and `writes` the ones that change the saved configuration. `active` is
what the running service holds: the reservations as of the last successful service/reconfigure
(`reconfigure_failures` and `add_reservation_failures` make that many calls fail first).
"""

import base64
import http.server
import json

WRITES = ("add_subnet", "set", "add_reservation", "del_reservation")


class FakeKea(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        server = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        if self.headers.get("Authorization") != server.auth:
            return self._reply({"status": 401}, 401)
        path = self.path.split("/api/kea/", 1)[1]
        server.calls.append(f"{method} {path}")
        if any(path.split("/")[-2 if path.startswith("dhcpv4/del_") else -1] == w
               or path.endswith(w) for w in WRITES):
            server.writes.append(f"{method} {path}")
        state = server.state
        if path == "dhcpv4/get":
            return self._reply({"dhcpv4": {"general": {
                "enabled": "1" if state["enabled"] else "0",
                "interfaces": {name: {"value": name.upper(), "selected": int(on)}
                               for name, on in state["interfaces"].items()}}}})
        if path == "dhcpv4/search_subnet":
            return self._reply({"rows": state["subnets"], "rowCount": len(state["subnets"])})
        if path == "dhcpv4/search_reservation":
            return self._reply({"rows": state["reservations"],
                                "rowCount": len(state["reservations"])})
        if path == "dhcpv4/add_subnet":
            row = {"uuid": f"subnet-{len(state['subnets']) + 1}", **body["subnet4"]}
            state["subnets"].append(row)
            return self._reply({"result": "saved", "uuid": row["uuid"]})
        if path == "dhcpv4/set":
            general = body["dhcpv4"]["general"]
            if "enabled" in general:
                state["enabled"] = general["enabled"] == "1"
            for name in state["interfaces"]:
                state["interfaces"][name] = name in general["interfaces"].split(",")
            return self._reply({"result": "saved"})
        if path == "dhcpv4/add_reservation":
            if state.get("add_reservation_failures", 0) > 0:
                state["add_reservation_failures"] -= 1
                return self._reply({"result": "failed"})
            row = {"uuid": f"res-{state['serial']}", **body["reservation"]}
            state["serial"] += 1
            state["reservations"].append(row)
            return self._reply({"result": "saved", "uuid": row["uuid"]})
        if path.startswith("dhcpv4/del_reservation/"):
            uuid = path.rsplit("/", 1)[1]
            state["reservations"] = [r for r in state["reservations"] if r["uuid"] != uuid]
            return self._reply({"result": "deleted"})
        if path == "service/reconfigure":
            if state.get("reconfigure_failures", 0) > 0:
                state["reconfigure_failures"] -= 1
                return self._reply({"status": "failed"})
            state["active"] = [dict(r) for r in state["reservations"]]
            return self._reply({"status": "ok"})
        return self._reply({"status": 404}, 404)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def serve(state):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeKea)
    server.auth = "Basic " + base64.b64encode(b"fixture-admin-key:fixture-admin-secret").decode()
    server.state, server.calls, server.writes = state, [], []
    return server
