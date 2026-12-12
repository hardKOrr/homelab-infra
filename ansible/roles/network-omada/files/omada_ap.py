#!/usr/bin/env python3
"""Check or apply a standalone TP-Link Omada EAP's SSIDs and radios over its web interface.

Usage:
  omada_ap.py plan      --state-dir DIR < device.json
  omada_ap.py apply     --state-dir DIR < device.json
  omada_ap.py bootstrap --state-dir DIR < device.json   (first login: set the admin login)
  omada_ap.py inform    --state-dir DIR < device.json   (give the AP a controller's inform URL)

device.json is {"name", "device": network_devices.<name>, "networks": networks:,
"passphrases": {SSID name: passphrase}}; bootstrap takes {"name", "device": {"address",
"https_port"}, "login": {"username", "password"}}; inform takes {"name", "device", "inform_url"}. The AP's login is OMADA_USER and
OMADA_PASSWORD in the environment (never printed). Prints one JSON object: changes, refused,
status, notes; exit 0 on success, 3 when the entry or the AP's state is refused, 2 on any other
failure.

The interface is the one the AP's own pages use, over HTTPS on port 443 with a self-signed
certificate: the certificate's SHA-256 is pinned by the entry's `tls_fingerprint`, else
recorded on first contact in <state-dir>/omada-ap-tls under the alias hli-<name>, and a
different certificate stops the run before anything is sent. A login is a form POST to `/`
(the password is the upper-case hex MD5) that sets the JSESSIONID cookie; `data/<page>.json`
is read with operation=read and written with form POSTs keyed by the page form's own field
names (a radio reads `status` but is written `wireless-bset-status`; a write under the wrong
name succeeds and changes nothing), so every write is checked by reading it back. Each radio
(radioID 0 is 2.4 GHz, 1 is 5 GHz) has its own SSID list and on/off state. SSH stays off. The
only pages written are wireless.basic, wireless.ssids, userAccount, forceChpwd and, in
bootstrap, webserver (to switch on Layer 3 accessibility, without which the AP answers only its own
subnet and the runner cannot reach it): the management VLAN and address (the `lan` page) are in
no request this script builds.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import ssl
import sys
import time
import urllib.parse

import omada_ap_model as model

FACTORY_LOGIN = {"username": "admin", "password": "admin"}
PAUSE = float(os.environ.get("OMADA_AP_PAUSE", "2"))  # between retries while the AP applies a write
SETTLE = float(os.environ.get("OMADA_AP_SETTLE", "90"))  # longest wait for the AP to answer or settle
# The fields the AP's SSID editor submits; an insert or update without them is dropped.
SSID_FORM = {"psk_cipher": "3", "psk_key_update": "0", "wpa_version": "2", "wpa_cipher": "3",
             "server": "0.0.0.0", "port": "0", "wpa_key": "", "acct_enable": "0",
             "acct_server": "0.0.0.0", "acct_port": "0", "acct_key": "", "acct_update_enable": "0",
             "acct_update_interval": "600", "wpa_key_update": "0", "guest": "0", "limit": "0",
             "limit_download": "0", "limit_download_unit": "0", "limit_upload": "0",
             "limit_upload_unit": "0"}


class DeviceError(Exception):
    pass


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest().upper()


class Ap:
    def __init__(self, host: str, port: int, secrets: list, alias: str, pinned: str = "",
                 state_dir: str = ""):
        self.host, self.port, self.secrets, self.alias = host, port, secrets, alias
        self.pinned = pinned.lower().replace(":", "").replace("sha256", "").strip()
        self.state_dir = state_dir
        self.seen = ""  # the certificate first met in this run, when nothing is pinned or recorded
        self.cookie = ""
        self.credentials: tuple = ()
        self.rows: dict = {}

    # -- transport ---------------------------------------------------------------------

    def _fingerprint_ok(self, conn) -> None:
        fp = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        known = self.pinned
        path = os.path.join(self.state_dir, "omada-ap-tls") if self.state_dir else ""
        if not known and path and os.path.exists(path):
            for line in open(path).read().splitlines():
                alias, _, value = line.partition(" ")
                if alias == self.alias:
                    known = value.strip()
        known = known or self.seen
        if known and known != fp:
            conn.close()
            raise PermissionError(
                f"{self.host}: its HTTPS certificate does not match the one pinned "
                f"({'tls_fingerprint' if self.pinned else path}); nothing was sent. If the AP "
                "was replaced or reset, remove that pin and run again")
        self.seen = fp
        if not known and path:
            os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
            with open(path, "a") as handle:
                handle.write(f"{self.alias} {fp}\n")

    def _http(self, method: str, path: str, form: dict | None = None, json_body: bool = False) -> tuple[int, dict, str]:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self.host, self.port, context=ctx, timeout=30)
        try:
            conn.connect()
            self._fingerprint_ok(conn)
            headers = {"Referer": f"https://{self.host}:{self.port}/", "Connection": "close"}
            if self.cookie:
                headers["Cookie"] = self.cookie
            body = None
            if form is not None:
                body = json.dumps(form) if json_body else urllib.parse.urlencode(form)
                headers["Content-Type"] = "application/json" if json_body else "application/x-www-form-urlencoded"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            response_headers = dict(resp.getheaders())
            cookie = next((v for k, v in response_headers.items() if k.lower() == "set-cookie"), "")
            if cookie:
                self.cookie = cookie.split(";")[0]
            return resp.status, response_headers, resp.read().decode("utf-8", "replace")
        finally:
            conn.close()

    def login(self, username: str, password: str) -> None:
        self.secrets.append(password)
        self.credentials = (username, password)
        self.cookie = ""
        try:
            _, headers, _ = self._http("POST", "/", {"username": username, "password": md5(password)})
        except PermissionError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise DeviceError(f"cannot reach the AP at {self.host}:{self.port}: {type(exc).__name__}")
        cookie = next((v for k, v in headers.items() if k.lower() == "set-cookie"), "")
        self.cookie = cookie.split(";")[0]
        if not self.cookie:
            raise DeviceError("the AP gave no session")
        verdict = self._json("GET", "/data/login.json?operation=read", relogin=False)
        if verdict.get("error") != 0:
            raise DeviceError("the AP refused the login "
                              f"({verdict.get('retryChances', '?')} tries left before it locks)")

    def _json(self, method: str, path: str, form: dict | None = None, relogin: bool = True) -> dict:
        """One request, retried while the AP is applying a change: a connection it drops, an
        empty or non-JSON reply and its `timeout: true` envelope (a session it has not yet
        taken up, or lost) all mean wait and ask again; a lost session logs in again."""
        deadline = time.monotonic() + SETTLE
        attempt = 0
        while True:
            attempt += 1
            try:
                status, _, text = self._http(method, path, form)
                if status == 404:
                    return {}
                reply = json.loads(text) if text.strip() else None
                if isinstance(reply, dict) and reply.get("timeout") not in (True, "true"):
                    return reply
            except PermissionError:
                raise
            except (OSError, http.client.HTTPException, ValueError):
                pass
            if time.monotonic() > deadline:
                raise DeviceError(f"the AP did not answer {path.split('?')[0]} in {int(SETTLE)}s")
            time.sleep(PAUSE)
            if relogin and attempt % 5 == 0 and self.credentials:
                self.login(*self.credentials)

    # -- reads -------------------------------------------------------------------------

    def read(self, page: str, radio: int | None = None) -> dict:
        query = f"operation=read" + ("" if radio is None else f"&radioID={radio}")
        return self._json("GET", f"/data/{page}.json?{query}")

    def info(self) -> dict:
        device = self.read("status.device").get("data") or {}
        sysmod = self.read("sysmod").get("data") or {}
        managed = self.read("managedMode")  # the AP answers errCode 200 while a controller manages it
        return {"identity": device.get("deviceName", ""), "firmware": device.get("firmwareVersion", ""),
                "bands": ["2.4"] + (["5"] if sysmod.get("radioMode5G") else []),
                "wpa3": bool(sysmod.get("supportWpa3")), "factory": bool(sysmod.get("factoryStatus")),
                "controller": managed.get("success") is False and managed.get("errCode") == 200}

    def read_wireless(self, bands: list) -> dict:
        """The radios' on/off state and each radio's SSID rows (also kept in self.rows)."""
        radios, self.rows = {}, {}
        for band in bands:
            radio = model.RADIO[band]
            radios[band] = (self.read("wireless.basic", radio).get("data") or {}).get("status") == "on"
            self.rows[band] = self.read("wireless.ssids", radio).get("data") or []
        return radios

    # -- writes ------------------------------------------------------------------------

    def write(self, page: str, form: dict) -> None:
        """One write, sent once: a lost answer is not a reason to repeat an insert, so callers
        read the change back. Only an answer that says the session was lost (the write was not
        taken) logs in again and sends it again."""
        form = form if "operation" in form else {"operation": "write", **form}
        for _ in range(3):
            try:
                status, _, text = self._http("POST", f"/data/{page}.json", form)
                reply = json.loads(text) if text.strip() else {}
            except PermissionError:
                raise
            except (OSError, http.client.HTTPException, ValueError):
                return
            if not (isinstance(reply, dict) and reply.get("timeout") in (True, "true")):
                return
            time.sleep(PAUSE)
            self.login(*self.credentials)
        raise DeviceError(f"the AP kept refusing the write to {page}: its session was lost")

    def wait_for(self, band: str, done) -> None:
        deadline = time.monotonic() + SETTLE
        radio = model.RADIO[band]
        while True:
            self.rows[band] = self.read("wireless.ssids", radio).get("data") or []
            if done(self.rows[band]):
                return
            if time.monotonic() > deadline:
                raise DeviceError(f"the AP did not show the change on {band} GHz in {int(SETTLE)}s")
            time.sleep(PAUSE)

    def set_radio(self, band: str, on: bool) -> None:
        radio = model.RADIO[band]
        self.write("wireless.basic", {"radioID": radio, "wireless-bset-status": "on" if on else "off"})
        deadline = time.monotonic() + SETTLE
        while (self.read("wireless.basic", radio).get("data") or {}).get("status") != ("on" if on else "off"):
            if time.monotonic() > deadline:
                raise DeviceError(f"the AP did not switch its {band} GHz radio {'on' if on else 'off'}")
            time.sleep(PAUSE)

    def ssid_form(self, name: str, ssid: dict) -> dict:
        return {**SSID_FORM, "ssidname": name, "vlanid": str(ssid["vlan"]),
                "ssidbcast": "0" if ssid["hidden"] else "1", "securityMode": "3",
                "psk_version": str(model.PSK_VERSION[ssid["security"]]), "psk_key": ssid["passphrase"]}

    def write_ssid(self, band: str, op: str, name: str, ssid: dict | None = None) -> None:
        radio, rows = model.RADIO[band], self.rows[band]
        at = next((i for i, r in enumerate(rows) if r["ssidname"] == name), None)
        if op == "remove":
            self.write("wireless.ssids", {"operation": "remove", "key": rows[at]["key"], "index": at,
                                          "radioID": radio})
            self.wait_for(band, lambda now: all(r["ssidname"] != name for r in now))
            return
        form = self.ssid_form(name, ssid)
        if op == "insert":
            self.write("wireless.ssids", {"key": "add", "operation": "insert", "index": len(rows),
                                          "old": "add", "new": json.dumps(form), "radioID": radio})
        else:
            self.write("wireless.ssids", {"key": rows[at]["key"], "operation": "update", "index": at,
                                          "old": json.dumps(rows[at]), "new": json.dumps(form),
                                          "radioID": radio})
        self.wait_for(band, lambda now: any(r["ssidname"] == name and row_matches(r, ssid) for r in now))

    def apply_ssid(self, change: dict) -> None:
        name, ssid = change["name"], change.get("ssid")
        for band in self.rows:
            has = any(r["ssidname"] == name for r in self.rows[band])
            if ssid is None or band not in ssid["bands"]:
                if has:
                    self.write_ssid(band, "remove", name)
            elif not has:
                self.write_ssid(band, "insert", name, ssid)
            elif not any(r["ssidname"] == name and row_matches(r, ssid) for r in self.rows[band]):
                self.write_ssid(band, "update", name, ssid)


def row_matches(row: dict, ssid: dict) -> bool:
    return (int(row["vlanid"]) == ssid["vlan"] and bool(int(row["ssidbcast"])) != ssid["hidden"]
            and model.read_security(row) == ssid["security"] and row.get("psk_key") == ssid["passphrase"])


def state_of(ap: Ap, info: dict, managed: bool) -> dict:
    state = {"identity": info["identity"], "ssids": {}, "radios": {}}
    if managed:
        state["radios"] = ap.read_wireless(info["bands"])
        state["ssids"] = model.merge_rows(ap.rows)
    return state


def run(opts, result: dict) -> None:
    req = json.load(sys.stdin)
    device = req["device"]
    secrets: list = []
    alias = f"hli-{req.get('name', 'ap')}"
    ap = Ap(str(device["address"]), int(device.get("https_port") or 443), secrets, alias,
            str(device.get("tls_fingerprint") or ""), opts.state_dir)
    if opts.mode == "bootstrap":
        if device.get("type") == "switch":
            from omada_switch_bootstrap import bootstrap as switch_bootstrap
            return switch_bootstrap(ap, req["login"], result)
        return bootstrap(ap, req["login"], result)
    if opts.mode == "inform":
        return inform(ap, req["inform_url"], result)
    if (device.get("mode") or "standalone") == "controller":
        result["notes"].append("mode controller: the AP was neither read nor changed")
        return
    ap.login(os.environ.get("OMADA_USER", ""), os.environ.get("OMADA_PASSWORD", ""))
    info = ap.info()
    if info["controller"]:
        raise PermissionError("a controller manages this AP: forget it on that controller or "
                              "reset it to factory defaults, then run this again")
    managed = device.get("ssids") is not None
    state = state_of(ap, info, managed)
    want = model.compile_desired(device, req.get("networks") or {}, req.get("passphrases") or {},
                                 {"bands": info["bands"], "wpa3": info["wpa3"]})
    changes = model.diff(want, state)
    result["changes"] = [c["describe"] for c in changes]
    result["notes"].append(f"firmware {info['firmware']}")
    if not changes:
        return
    result["status"] = "differs"
    if opts.mode != "apply":
        return
    if any(c["op"] == "name" for c in changes):
        raise PermissionError(f"the AP's web interface cannot rename it (it is "
                              f"{info['identity']!r}); drop identity from the entry or set it "
                              "to the AP's own name")
    if any(c["op"] in ("add", "set") and c["ssid"]["passphrase"] is None for c in changes):
        raise PermissionError("an SSID has no stored passphrase; the job generates and stores "
                              "it before applying")
    ssid_changes = [c for c in changes if c["section"] == "ssid"]
    for change in sorted(ssid_changes, key=lambda c: c["op"] != "remove"):  # free names first
        ap.apply_ssid(change)
    for change in (c for c in changes if c["section"] == "radio"):
        ap.set_radio(change["band"], change["on"])
    after = state_of(ap, info, managed)
    left = model.diff(want, after)
    if left:
        raise DeviceError("still differs after apply: " + "; ".join(c["describe"] for c in left))
    result["status"] = "applied"


def inform(ap: Ap, url: str, result: dict) -> None:
    """Point the AP at a controller: the `controllerSetting` page's Controller Inform URL, which
    the AP uses to find the controller that then lists it as pending (the switch is given the same
    through its CLI). The page is read and written with POST; its form fields are controllerUrl
    (host only), dPort, mPort and omadacId (confirmed on EAP615-Wall 1.5.4 from its page script).
    The firmware fills in the omadacId itself."""
    host, _, port = url.split("://")[-1].split("?")[0].partition(":")
    ap.login(os.environ.get("OMADA_USER", ""), os.environ.get("OMADA_PASSWORD", ""))
    ap.write("controllerSetting", {"controllerUrl": host, "dPort": port or "29810", "mPort": "0",
                                   "omadacId": ""})
    held = ap._json("POST", "/data/controllerSetting.json", {"operation": "read"}).get("data") or {}
    if held.get("controllerUrl") != host:
        raise DeviceError(f"the AP did not keep the inform URL {host} (it holds "
                          f"{held.get('controllerUrl') or 'none'})")
    result["status"] = "applied"
    result["notes"].append("the controller's inform URL was set on the AP")


def bootstrap(ap: Ap, login: dict, result: dict) -> None:
    """Set the AP's admin login to the seed's. A factory unit takes it through the page that
    forces a password change, a configured one through the account page; a different existing
    login is refused."""
    if login["password"].upper() == "ADMIN":
        raise PermissionError("the AP does not accept the password 'admin'")
    try:
        ap.login(login["username"], login["password"])
        seeded = True
    except DeviceError as exc:
        if "cannot reach" in str(exc):
            raise
        seeded = False
    if seeded:
        result["notes"].append("the AP already has the seed login")
        ensure_l3_access(ap, result)
        return
    try:
        ap.login(FACTORY_LOGIN["username"], FACTORY_LOGIN["password"])
    except DeviceError:
        raise PermissionError("the AP's login is neither the factory default nor the seed "
                              "file's; reset the AP or fix the seed, nothing was changed")
    ap.secrets.append(login["password"])
    if ap.info()["factory"]:
        ap.write("forceChpwd", {"new-username": login["username"],
                                "new-password": md5(login["password"])})
    else:
        ap.write("userAccount", {"curUserName": FACTORY_LOGIN["username"],
                                 "newUserName": login["username"],
                                 "curPassword": md5(FACTORY_LOGIN["password"]),
                                 "newPwd": md5(login["password"])})
    deadline = time.monotonic() + SETTLE
    while True:
        try:
            ap.login(login["username"], login["password"])
            break
        except DeviceError:
            if time.monotonic() > deadline:
                raise DeviceError("the AP did not take the new login")
            time.sleep(PAUSE)
    ensure_l3_access(ap, result)
    result["status"] = "applied"


def ensure_l3_access(ap: Ap, result: dict) -> None:
    """Switch on the AP's Layer 3 accessibility (default off): the AP then serves requests from
    other subnets, which is how the runner reaches it. Its other web server settings are
    written back as read."""
    data = ap.read("webserver").get("data") or {}
    if data.get("l3AccessEnable"):
        return
    flag = lambda key: "true" if data.get(key) else "false"  # noqa: E731
    ap.write("webserver", {"secureConnEnable": flag("secureConnEnable"), "l3AccessEnable": "true",
                           "unsafeTlsEn": flag("unsafeTlsEn"), "olderKitsEn": flag("olderKitsEn"),
                           "httpConnEnable": flag("httpConnEnable"),
                           "secureServerPort": str(data.get("secureServerPort", 443)),
                           "serverPort": str(data.get("serverPort", 80)),
                           "sessionTimeout": str(data.get("sessionTimeout", 15))})
    deadline = time.monotonic() + SETTLE
    while not (ap.read("webserver").get("data") or {}).get("l3AccessEnable"):
        if time.monotonic() > deadline:
            raise DeviceError("the AP did not switch on Layer 3 accessibility")
        time.sleep(PAUSE)
    result["notes"].append("Layer 3 accessibility switched on")
    result["status"] = "applied"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply", "bootstrap", "inform"])
    parser.add_argument("--state-dir", default="")
    opts = parser.parse_args()
    result = {"status": "matches", "changes": [], "refused": [], "notes": []}
    try:
        run(opts, result)
        code = 0
    except (PermissionError, model.ConfigError) as exc:
        result["error"], code = str(exc), 3
        result["refused"] = [str(exc)]
    except (DeviceError, OSError, ValueError, KeyError) as exc:
        result["error"], code = f"{type(exc).__name__}: {exc}", 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
