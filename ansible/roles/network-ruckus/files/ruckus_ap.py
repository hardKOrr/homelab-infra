#!/usr/bin/env python3
"""Check or apply a Ruckus Unleashed access point's SSIDs through aioruckus.

Usage:
  ruckus_ap.py plan  --state-dir DIR < device.json
  ruckus_ap.py apply --state-dir DIR < device.json

device.json is {"name", "device": network_devices.<name>, "networks": networks:,
"passphrases": {SSID name: passphrase}, "tested_firmware": [version-num, ...]}. The AP's
login is RUCKUS_USER and RUCKUS_PASSWORD in the environment (never printed). Prints one JSON
object: status (matches, differs, applied), firmware, changes, refused, notes and, on a
failure, error; exit 0 on success, 3 when the entry or the AP's state is refused, 2 on any
other failure.

aioruckus drives the AJAX interface Unleashed's own web pages use (`_conf.jsp`,
`_cmdstat.jsp`). The AP's self-signed HTTPS certificate is pinned: by the entry's
`tls_fingerprint` (SHA-256), else recorded on first contact in <state-dir>/ruckus-tls under
the alias hli-<name>; a different certificate stops the run before the login is sent, and
every later connection is held to the same certificate. An Unleashed member that redirects
to a master at another address meets a different certificate and stops; give the master's
address.

Before the first change this run makes, if <state-dir>/ruckus-wlans/<name>.xml does not exist
yet, the AP's WLAN list is written there (mode 0600) with every secret attribute removed: the
list as it was before homelab-infra first changed the AP. The only requests that write are
WLAN add, edit and delete: the management VLAN and address are in no request this script
builds.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import ssl
import sys
import xml.etree.ElementTree as ET

import ruckus_model as model

TIMEOUT = float(os.environ.get("RUCKUS_TIMEOUT", "20"))


class DeviceError(Exception):
    pass


class Refused(Exception):
    pass


def emit(result: dict, secrets: list, code: int) -> None:
    text = json.dumps(result, sort_keys=True)
    for secret in secrets:
        if secret:
            text = text.replace(json.dumps(secret)[1:-1], "********")
    print(text)
    sys.exit(code)


def fingerprint(host: str, port: int) -> str:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as raw, \
                ctx.wrap_socket(raw) as tls:
            return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
    except OSError as exc:
        raise DeviceError(f"cannot reach the AP at {host}:{port}: {type(exc).__name__}")


def pin(name: str, device: dict, host: str, port: int, state_dir: str) -> str:
    """The certificate's SHA-256 after holding it to the pin; records it on first contact."""
    seen = fingerprint(host, port)
    wanted = str(device.get("tls_fingerprint") or "").lower().replace(":", "")
    wanted = wanted.removeprefix("sha256").strip()
    path = os.path.join(state_dir, "ruckus-tls")
    alias = f"hli-{name}"
    if not wanted and os.path.exists(path):
        for line in open(path).read().splitlines():
            key, _, value = line.partition(" ")
            if key == alias:
                wanted = value.strip()
    if wanted and wanted != seen:
        raise PermissionError(
            f"{host}: its HTTPS certificate does not match the one pinned "
            f"({'tls_fingerprint' if device.get('tls_fingerprint') else path}); nothing was "
            "sent. If the AP was replaced or reset, remove that pin and run again")
    if not wanted:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(path, "a") as handle:
            handle.write(f"{alias} {seen}\n")
    return seen


def scrub(xml: str) -> str:
    """The WLAN list with every x- attribute and its plain twin removed (aioruckus's own
    redaction rule: each secret arrives as x-<attr>, decrypted, next to <attr>)."""
    root = ET.fromstring(xml)
    for element in root.iter():
        for key in [k for k in element.attrib if k.startswith("x-")]:
            element.attrib.pop(key)
            element.attrib.pop(key[2:], None)
    return ET.tostring(root, encoding="unicode")


async def session_for(host: str, port: int, digest: str, username: str, password: str):
    import aiohttp
    from aioruckus import AjaxSession

    web = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        connector=aiohttp.TCPConnector(ssl=aiohttp.Fingerprint(bytes.fromhex(digest))))
    target = host if port == 443 else f"{host}:{port}"
    return AjaxSession(web, target, username, password, auto_cleanup_websession=True)


async def read_state(api) -> dict:
    return {w["name"]: model.read_wlan(w) for w in await api.get_wlans()}


async def run(args, body: dict, secrets: list) -> dict:
    from aioruckus.abcsession import ConfigItem
    from aioruckus.const import PatchNewAttributeMode, SystemStat

    name, device = str(body["name"]), body.get("device") or {}
    networks, passphrases = body.get("networks") or {}, body.get("passphrases") or {}
    secrets.extend(passphrases.values())
    want = model.compile_desired(device, networks, passphrases)
    port = int(device.get("https_port") or 443)
    if port == 8443:
        raise model.ConfigError("https_port 8443 makes aioruckus treat the AP as SmartZone; "
                                "use the port Unleashed's web interface answers on")
    host = str(device["address"])
    digest = pin(name, device, host, port, args.state_dir)
    username = os.environ.get("RUCKUS_USER", "")
    password = os.environ.get("RUCKUS_PASSWORD", "")
    secrets.append(password)
    result = {"status": "matches", "firmware": "", "changes": [], "refused": [], "notes": []}
    session = await session_for(host, port, digest, username, password)
    try:
        try:
            await session.login()
        except Exception as exc:  # aioruckus raises its own and aiohttp's errors
            raise DeviceError(f"cannot log in to the AP at {host}:{port}: "
                              f"{type(exc).__name__}: {exc}")
        api = session.api
        info = await api.get_system_info(SystemStat.SYSINFO)
        sysinfo = info.get("sysinfo") or {}
        version = str(sysinfo.get("version-num") or sysinfo.get("version") or "")
        result["firmware"] = str(sysinfo.get("version") or version)
        tested = body.get("tested_firmware") or []
        firmware_ok = model.firmware_tested(version, tested)
        if not firmware_ok:
            message = (f"Unleashed firmware {version or '(unreported)'} is not one the role "
                       f"lists as tested ({', '.join(map(str, tested)) or 'none'})")
            if args.mode == "apply":
                result["refused"].append(message + "; nothing was changed")
                return result
            result["notes"].append(message + "; an apply refuses it")
        if want is None:
            result["notes"].append("the entry declares no ssids; no WLAN was read or changed")
            return result
        state = await read_state(api)
        clash = model.clashes(want, state)
        if clash:
            result["refused"].append(
                f"ssid {', '.join(clash)}: a WLAN of that name exists without "
                f"{model.OWNER!r} in its description; nothing was changed. Rename one, or "
                "write the marker into that WLAN's description to hand it to homelab-infra")
            return result
        changes = model.diff(want, state)
        result["changes"] = [c["describe"] for c in changes]
        if not changes:
            return result
        result["status"] = "differs"
        if args.mode != "apply":
            return result

        backup = os.path.join(args.state_dir, "ruckus-wlans", f"{name}.xml")
        if not os.path.exists(backup):
            os.makedirs(os.path.dirname(backup), mode=0o700, exist_ok=True)
            xml = scrub(await session.get_conf_str(ConfigItem.WLANSVC_LIST))
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(xml)
            result["notes"].append(f"saved the WLAN list before the first change to {backup}")

        missing = [c["name"] for c in changes if c["op"] != "remove"
                   and c["ssid"]["passphrase"] is None]
        if missing:
            raise DeviceError(f"ssid {', '.join(missing)} has no passphrase; nothing was "
                              "changed (an apply from the runner generates and stores it)")
        for change in [c for c in changes if c["op"] == "remove"]:
            await api.do_delete_wlan(change["name"])
        # An add is one request that already carries the ownership marker, so a run that
        # stops part way never leaves a WLAN the next run would refuse as someone else's.
        for change in [c for c in changes if c["op"] != "remove"]:
            ssid, phrase = change["ssid"], change["ssid"]["passphrase"]
            attrs = {**model.patch(ssid),
                     "wpa": {"passphrase": phrase, "sae-passphrase": phrase}}
            if change["op"] == "add":
                await api.do_clone_wlan({"name": change["name"], "ssid": change["name"], **attrs})
            else:
                await api.do_edit_wlan(change["name"], attrs, PatchNewAttributeMode.ADD)
        after = model.diff(want, await read_state(api))
        if after:
            raise DeviceError("the AP still differs after the apply: "
                              + "; ".join(c["describe"] for c in after))
        result["status"] = "applied"
        return result
    finally:
        await session.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["plan", "apply"])
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args()
    secrets: list = []
    try:
        body = json.load(sys.stdin)
        result = asyncio.run(run(args, body, secrets))
    except (model.ConfigError, PermissionError) as exc:
        emit({"status": "refused", "refused": [str(exc)], "error": str(exc)}, secrets, 3)
    except Exception as exc:  # report every failure as JSON, never a traceback with values
        emit({"status": "failed", "error": f"{type(exc).__name__}: {exc}"}, secrets, 2)
    if result["refused"]:
        emit({**result, "status": "refused", "error": "; ".join(result["refused"])}, secrets, 3)
    emit(result, secrets, 0)


if __name__ == "__main__":
    main()
