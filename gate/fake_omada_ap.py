#!/usr/bin/env python3
"""A fake standalone Omada EAP web interface (HTTPS, self-signed), for gate/test-network-omada-ap.py.

`Fake(state).start()` returns the port. It behaves as the EAP615-Wall's firmware 1.5.4 does where
the client has to care: a login is a form POST to `/` with the upper-case MD5 of the password
and sets a JSESSIONID cookie; data requests need that cookie and a Referer, else they get the
`timeout: true` envelope (so does the first `flaky` request after a login); reads are
data/<page>.json?operation=read, and wireless.basic and wireless.ssids drop the connection
without radioID; a wireless.basic write changes the radio only under its form name
`wireless-bset-status` (`status` is accepted and ignored); an SSID insert or update without every
field of the AP's editor form drops the connection; the account page changes a configured unit's
login, forceChpwd a factory unit's; controllerSetting exists only on a controller-managed AP; webserver holds Layer 3 accessibility (`l3`); a controllerSetting write keeps the inform URL (`inform`); `down` drops every connection.

The state is a dict: login {"username", "password"}, device_name, factory, controller (a non-empty
string when a controller manages the AP), bands, wpa3, flaky, mgmt {"vlan", "address"}, radios
{"0": "on"|"off", "1": ...}, rows {"0": [row], "1": [row]} (use `row()`), and the logs writes (one
entry per changing request) and requests (every path).
"""

import hashlib
import json
import os
import ssl
import subprocess
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

FIELDS = ["ssidname", "vlanid", "ssidbcast", "securityMode", "psk_version", "psk_cipher", "psk_key",
          "psk_key_update", "wpa_version", "wpa_cipher", "server", "port", "wpa_key", "acct_enable",
          "acct_server", "acct_port", "acct_key", "acct_update_enable", "acct_update_interval",
          "wpa_key_update", "guest", "limit", "limit_download", "limit_download_unit",
          "limit_upload", "limit_upload_unit"]
ENVELOPE = {"success": True, "timeout": True, "version": "1.00", "mode": "accessPoint", "status": -1,
            "ip": "192.0.2.1", "username": "admin", "firstLogin": False, "devInfo": "EAP615-Wall"}
_CERT = []


def md5(text):
    return hashlib.md5(text.encode()).hexdigest().upper()


def password_hash(login):
    return login.get("md5") or md5(login["password"])


def row(name, vlan=0, hidden=False, security="wpa2-wpa3", psk="", key=1):
    """An SSID row as the AP returns it."""
    return {"ssidname": name, "vlanid": vlan, "ssidbcast": 0 if hidden else 1, "guest": 0,
            "portal": 0, "key": key, "owe_ssid": False, "limit": False,
            "securityMode": 0 if security == "open" else 3,
            "psk_version": {"wpa2": 2, "wpa2-wpa3": 4}.get(security, 3), "psk_cipher": 3,
            "psk_key": psk, "psk_key_update": 0}


def certificate(fresh=False):
    """One self-signed certificate (key and cert files) for every fake in the process."""
    if fresh:
        return _make_cert()
    if not _CERT:
        _CERT.extend(_make_cert())
    return _CERT


def _make_cert():
    if True:
        tmp = tempfile.mkdtemp(prefix="fake-omada-cert-")
        key, cert = os.path.join(tmp, "key.pem"), os.path.join(tmp, "cert.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=fake-eap", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        return [key, cert]


def fingerprint():
    der = ssl.PEM_cert_to_DER_cert(open(certificate()[1]).read())
    return hashlib.sha256(der).hexdigest()


class Fake:
    def __init__(self, state, fresh_cert=False):
        self.state = state
        for key, value in {"writes": [], "requests": [], "controller": "", "factory": False,
                           "mgmt": {"vlan": 10, "address": "192.0.2.50"}, "flaky": 0,
                           "bands": ["2.4", "5"], "wpa3": True, "device_name": "EAP615-Wall-FF",
                           "radios": {"0": "off", "1": "off"}, "rows": {"0": [], "1": []},
                           "session": "", "l3": False, "login_error": 0, "tries": 30, "left": 0}.items():
            state.setdefault(key, value)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, body, code=200, headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def drop(self):
                self.close_connection = True
                self.connection.close()

            def authed(self):
                st = fake.state
                if (self.headers.get("Cookie") != f"JSESSIONID={st['session']}" or not st["session"]
                        or not self.headers.get("Referer")):
                    return False
                if st["left"] > 0:
                    st["left"] -= 1
                    return False
                return True

            def do_GET(self):
                st = fake.state
                if st.get("down"):
                    return self.drop()
                url = urllib.parse.urlparse(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                st["requests"].append(f"GET {url.path}")
                page = url.path.removeprefix("/data/").removesuffix(".json")
                if url.path == "/":
                    return self.send(b"<html>login</html>")
                if page == "login":
                    return self.send({"error": st["login_error"], "retryChances": st["tries"]})
                if not self.authed():
                    return self.send(ENVELOPE)
                ok = {"success": True, "timeout": False, "error": 0}
                if page == "status.device":
                    return self.send({**ok, "data": {"deviceName": st["device_name"],
                                                     "deviceModel": "EAP615-Wall",
                                                     "firmwareVersion": "1.5.4 Build 20250515"}})
                if page == "sysmod":
                    return self.send({**ok, "data": {"radioMode2G": 180, "supportWpa3": int(st["wpa3"]),
                                                     "radioMode5G": 352 if "5" in st["bands"] else 0,
                                                     "factoryStatus": st["factory"]}})
                if page == "managedMode":
                    # A controller-managed AP answers errCode 200; the real AP has no GET
                    # controllerSetting (404): that page is read with POST.
                    return self.send({"success": not st["controller"], "timeout": False,
                                      "errCode": 200 if st["controller"] else 0})
                if page == "webserver":
                    return self.send({"success": True, "errCode": 0, "data": {
                        "secureConnEnable": True, "secureServerPort": 443, "serverPort": 80,
                        "sessionTimeout": 15, "l3AccessEnable": st["l3"], "unsafeTlsEn": False,
                        "olderKitsEn": False, "httpConnEnable": False}})
                if page == "lan":
                    return self.send({**ok, "data": {"connType": "static", "gateWay": "192.0.2.1"}})
                if page == "userAccount":
                    return self.send({**ok, "data": {"curUserName": st["login"]["username"]}})
                if page in ("wireless.basic", "wireless.ssids"):
                    radio = query.get("radioID")
                    if radio not in ("0", "1"):
                        return self.drop()
                    if page == "wireless.basic":
                        return self.send({**ok, "data": {"status": st["radios"][radio]}})
                    st.setdefault("wlan_reads", []).append(radio)
                    return self.send({**ok, "data": [dict(r) for r in st["rows"][radio]],
                                      "others": {"max_rules": 8}})
                self.send(b"<html>404</html>", 404)

            def do_POST(self):
                st = fake.state
                if st.get("down"):
                    return self.drop()
                url = urllib.parse.urlparse(self.path)
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}
                st["requests"].append(f"POST {url.path}")
                if url.path == "/":
                    if (form.get("username") == st["login"]["username"]
                            and form.get("password") == password_hash(st["login"])):
                        st["session"], st["login_error"], st["left"] = "sess-" + md5(raw)[:8], 0, st["flaky"]
                        return self.send(b"", headers={"Set-Cookie": f"JSESSIONID={st['session']}; Path=/"})
                    st["login_error"], st["tries"] = 1, st["tries"] - 1
                    return self.send(b"", headers={"Set-Cookie": "JSESSIONID=nope; Path=/"})
                if not self.authed():
                    return self.send(ENVELOPE)
                page = url.path.removeprefix("/data/").removesuffix(".json")
                if page == "controllerSetting" and form.get("operation") == "read":
                    return self.send({"success": True, "timeout": False, "data": {
                        "cloudEnable": False, "cloudStatus": 0, "controllerUrl": st["inform"],
                        "dPort": 29810, "mPort": 0, "omadacId": "00000000000000000000000000000000"}})
                if form.get("operation") not in ("write", "insert", "update", "remove"):
                    return self.drop()
                st["writes"].append(f"{form['operation']} {page}")
                if page == "wireless.basic":
                    if form.get("radioID") not in ("0", "1"):
                        return self.drop()
                    if "wireless-bset-status" in form:
                        st["radios"][form["radioID"]] = form["wireless-bset-status"]
                    return self.send(b"")
                if page == "wireless.ssids":
                    return self.ssids(form)
                if page == "controllerSetting":
                    st["inform"] = form.get("controllerUrl", "")
                    return self.send({"success": True, "timeout": False, "error": 0})
                if page == "webserver":
                    st["l3"] = form.get("l3AccessEnable") == "true"
                    return self.send({"success": True, "errCode": 0, "data": {"relogin": False}})
                if page == "userAccount" and not st["factory"]:
                    if (form.get("curUserName") != st["login"]["username"]
                            or form.get("curPassword") != password_hash(st["login"])
                            or len(form.get("newPwd", "")) != 32):
                        return self.send({"success": True, "errCode": 41002})
                    st["login"] = {"username": form["newUserName"], "password": ""}
                    st["login"]["md5"] = form["newPwd"]
                    st["session"] = ""
                    return self.send({"success": True, "timeout": False, "error": 0})
                if page == "forceChpwd" and st["factory"]:
                    st["login"] = {"username": form["new-username"], "password": "", "md5": form["new-password"]}
                    st["factory"], st["session"] = False, ""
                    return self.send({"success": True, "timeout": False, "error": 0})
                self.send(b"<html>404</html>", 404)

            def ssids(self, form):
                st = fake.state
                radio, rows = form.get("radioID"), None
                if radio not in ("0", "1"):
                    return self.drop()
                rows = st["rows"][radio]
                if form["operation"] == "remove":
                    rows[:] = [r for r in rows if str(r["key"]) != form.get("key")]
                else:
                    new = json.loads(form["new"])
                    if any(f not in new for f in FIELDS):
                        return self.drop()
                    if form["operation"] == "insert":
                        key = max([r["key"] for r in rows] + [0]) + 1
                        rows.append({**row(new["ssidname"], key=key)})
                        target = rows[-1]
                    else:
                        target = next((r for r in rows if str(r["key"]) == form["key"]), None)
                        if target is None:
                            return self.drop()
                    target.update(ssidname=new["ssidname"], vlanid=int(new["vlanid"]),
                                  ssidbcast=int(new["ssidbcast"]), securityMode=int(new["securityMode"]),
                                  psk_version=int(new["psk_version"]), psk_key=new["psk_key"])
                return self.send({"success": True, "timeout": False, "error": 0,
                                  "data": [dict(r) for r in rows]})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        key, cert = certificate(fresh_cert)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
