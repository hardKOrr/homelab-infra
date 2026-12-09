#!/usr/bin/env python3
"""A fake Ruckus Unleashed web interface (HTTPS, self-signed), for gate/test-network-ruckus.py.

`Fake(state).start()` returns the port. It answers the AJAX requests aioruckus makes, shaped as
an R650 on Unleashed 200.19 answers them: `/` redirects to /admin/login.jsp; a GET of the login
page with the right username and password redirects and returns the CSRF token in the
HTTP_X_CSRF_TOKEN header with a session cookie, a wrong one returns 200; `_cmdstat.jsp` and
`_conf.jsp` need the cookie and token, else redirect to the login page. `getstat comp=system`
returns sysinfo; `getconf` returns wlansvc-list (each passphrase as x-passphrase and
x-sae-passphrase, decrypted as DECRYPT_X asks), the standard WLAN template and empty policy
lists; `addobj`, `updobj` and `delobj` on wlansvc-list add, replace and remove a WLAN, and a
second WLAN of one name is refused with an xmsg as Unleashed does.

The state is a dict: login {"username", "password"}, firmware (version-num), wlans [wlan()],
and the logs writes (one "<action> <comp>" per changing request) and requests (every request
body or path).
"""

import secrets
import ssl
import threading
import urllib.parse
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer

from fake_omada_ap import certificate

TEMPLATE = {"name": "Ruckus-Wireless 1", "ssid": "Ruckus-Wireless 1", "description": "",
            "usage": "user", "is-guest": "false", "authentication": "open",
            "encryption": "wpa23-mixed", "close-system": "false", "vlan-id": "1",
            "dvlan": "disabled", "enable-type": "0", "wlan-bind-24g": "true",
            "wlan-bind-5g": "true", "wlan-bind-6g": "true", "acl-id": "1"}
WPA = {"cipher": "aes", "dynamic-psk": "disabled", "dpsk-type": "friendly"}
POLICY_LISTS = ("acl-list", "urlfilteringpolicy-list", "precedence-list", "devicepolicy-list",
                "avppolicy-list", "policy-list", "policy6-list")


def wlan(name, vlan=1, description=None, encryption="wpa2", passphrase="someone-elses-pass",
         hidden=False, wid=None):
    """A WLAN as the fake stores it: wlansvc attributes and its wpa passphrases."""
    attrs = {**TEMPLATE, "name": name, "ssid": name,
             "description": name if description is None else description,
             "encryption": encryption, "vlan-id": str(vlan),
             "close-system": "true" if hidden else "false", "id": str(wid or 0)}
    return {"attrs": attrs, "wpa": {**WPA, "passphrase": passphrase,
                                    "sae-passphrase": passphrase if encryption != "wpa2" else ""}}


def _render(entry):
    el = ET.Element("wlansvc", entry["attrs"])
    wpa = {k: v for k, v in entry["wpa"].items() if k not in ("passphrase", "sae-passphrase")}
    wpa["x-passphrase"] = entry["wpa"].get("passphrase", "")
    wpa["x-sae-passphrase"] = entry["wpa"].get("sae-passphrase", "")
    ET.SubElement(el, "wpa", wpa)
    return el


def _envelope(rid, body=""):
    return (f'<?xml version="1.0" encoding="utf-8"?><!DOCTYPE ajax-response><ajax-response>'
            f'<response type="object" id="{rid}">{body}</response></ajax-response>')


class Fake:
    def __init__(self, state):
        state.setdefault("login", {"username": "admin", "password": "admin-pass"})
        state.setdefault("firmware", "200.19.7.11")
        state.setdefault("wlans", [])
        state.setdefault("writes", [])
        state.setdefault("requests", [])
        for index, entry in enumerate(state["wlans"], start=1):
            if entry["attrs"]["id"] == "0":
                entry["attrs"]["id"] = str(index)
        self.state = state
        self.token = secrets.token_hex(5)
        self.cookie = secrets.token_hex(8)
        self.server = None

    # -- request handling ----------------------------------------------------------------

    def handle(self, method, path, headers, body):
        state = self.state
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        state["requests"].append(f"{method} {url.path} {body}".strip())
        if url.path == "/":
            return 302, {"Location": "/admin/login.jsp"}, ""
        if url.path == "/admin/login.jsp":
            if "logout" in query:
                return 200, {}, "<html></html>"
            login = state["login"]
            if query.get("username") == login["username"] and query.get("password") == login["password"]:
                return 302, {"Location": "/admin/dashboard.jsp", "HTTP_X_CSRF_TOKEN": self.token,
                             "Set-Cookie": f"-ejs-session-={self.cookie}; Path=/; Secure"}, ""
            return 200, {}, "<html>login</html>"
        authed = (f"-ejs-session-={self.cookie}" in headers.get("Cookie", "")
                  and headers.get("X-CSRF-Token") == self.token)
        if url.path in ("/admin/_cmdstat.jsp", "/admin/_conf.jsp") and not authed:
            return 302, {"Location": "/admin/login.jsp"}, ""
        if url.path == "/admin/_cmdstat.jsp":
            return 200, {}, self.cmdstat(ET.fromstring(body))
        if url.path == "/admin/_conf.jsp":
            return 200, {}, self.conf(ET.fromstring(body))
        return 404, {}, ""

    def cmdstat(self, req):
        if req.get("comp") == "system":
            fw = self.state["firmware"]
            return _envelope("DEH", f'<response><sysinfo version="{fw} build 283" '
                                    f'version-num="{fw}" build-num="283" model="R650"/></response>')
        return _envelope("DEH")

    def conf(self, req):
        action, comp = req.get("action"), req.get("comp")
        if action == "getconf":
            if comp == "wlansvc-list":
                root = ET.Element("wlansvc-list")
                for entry in self.state["wlans"]:
                    root.append(_render(entry))
                return _envelope(f"{comp}.0.5", ET.tostring(root, encoding="unicode"))
            if comp == "wlansvc-standard-template":
                el = _render({"attrs": dict(TEMPLATE), "wpa": {**WPA, "passphrase": "",
                                                               "sae-passphrase": ""}})
                return _envelope(f"{comp}.0.5", ET.tostring(el, encoding="unicode"))
            if comp in POLICY_LISTS:
                return _envelope(f"{comp}.0.5", f"<{comp}/>")
            return _envelope(f"{comp}.0.5", f"<{comp}/>")
        if comp != "wlansvc-list" or action not in ("addobj", "updobj", "delobj"):
            self.state["writes"].append(f"{action} {comp}")
            return _envelope(comp or "x", '<xmsg lmsg="the fake refuses this request"/>')
        self.state["writes"].append(f"{action} {comp}")
        el = req.find("wlansvc")
        wlans = self.state["wlans"]
        if action == "delobj":
            self.state["wlans"] = [w for w in wlans if w["attrs"]["id"] != el.get("id")]
            return _envelope(comp)
        attrs = {k: v for k, v in el.attrib.items() if not k.startswith("x-")}
        wpa_el = el.find("wpa")
        wpa = {k: v for k, v in (wpa_el.attrib if wpa_el is not None else {}).items()
               if not k.startswith("x-")}
        if action == "addobj":
            if any(w["attrs"]["name"] == attrs["name"] for w in wlans):
                return _envelope(comp, '<xmsg lmsg="The WLAN name already exists."/>')
            attrs["id"] = str(max([int(w["attrs"]["id"]) for w in wlans] + [0]) + 1)
            wlans.append({"attrs": attrs, "wpa": wpa})
            return _envelope(comp)
        for index, existing in enumerate(wlans):
            if existing["attrs"]["id"] == attrs.get("id"):
                wlans[index] = {"attrs": attrs, "wpa": wpa}
                return _envelope(comp)
        return _envelope(comp, '<xmsg lmsg="no such WLAN"/>')

    # -- server --------------------------------------------------------------------------

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _serve(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                status, headers, text = fake.handle(method, self.path, dict(self.headers), body)
                data = text.encode()
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._serve("GET")

            def do_POST(self):
                self._serve("POST")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        key, cert = certificate()
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
