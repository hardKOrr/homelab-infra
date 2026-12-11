"""TP-Link Omada standalone access point (EAP) model: desired state and difference.

Pure functions, no I/O; omada_ap.py drives the AP's web interface and applies what this plans.

An entry (config/infrastructure.yml `network_devices.<name>`, kind `omada`, type `ap`, mode
`standalone`) declares, beyond address and managed:

  identity   the AP's device name. The standalone web interface shows it read-only, so a
             name that differs is listed by check and refused by apply.
  ssids      "<SSID name>": {network, hidden, bands, security}. `network` is a networks: key and
             the SSID's VLAN is that network's `vlan`; `bands` (default: every band the AP
             has) is a list of 2.4, 5, 6; `security` (default wpa2-wpa3) is wpa2-wpa3, wpa2 or
             wpa3; `hidden` (default false) hides the name. The AP's SSIDs not listed are
             removed; an entry without `ssids` leaves them and the radios alone. Each
             passphrase is the Vaultwarden field `ssid/<SSID name>`, passed in as
             `passphrases`. A radio is on when an SSID uses its band and off otherwise.

The AP's management VLAN and address are never declared and never written.
"""

from __future__ import annotations

from omada_model import ConfigError, network_vlan  # noqa: F401

BANDS = ["2.4", "5", "6"]
RADIO = {"2.4": 0, "5": 1}  # the AP's radioID per band
PSK_VERSION = {"wpa2": 2, "wpa2-wpa3": 4}  # the AP's psk_version; it has no WPA3-only mode
SECURITY = ["wpa2-wpa3", "wpa2", "wpa3"]
KNOWN = {"kind", "type", "mode", "address", "managed", "https_port", "tls_fingerprint", "identity",
         "controller", "controller_address", "site", "mac", "bootstrap_from", "dhcp_reservation",
         "ssids"}


def compile_desired(device: dict, networks: dict, passphrases: dict, ap: dict) -> dict:
    """The entry as {identity, ssids, radios}. `ap` is what the AP reports: {bands, wpa3}."""
    unknown = sorted(set(device) - KNOWN)
    if unknown:
        raise ConfigError(f"unknown key(s) {', '.join(unknown)} for kind omada, type ap")
    want = {"identity": None, "ssids": None, "radios": None}
    if device.get("identity") is not None:
        want["identity"] = str(device["identity"])
    ssids = device.get("ssids")
    if ssids is None:
        return want
    if not isinstance(ssids, dict):
        raise ConfigError("ssids must be a mapping of SSID name to its settings")
    want["ssids"] = {}
    for name, spec in ssids.items():
        name = str(name)
        where = f"ssids.{name}"
        if not name or len(name.encode()) > 32:
            raise ConfigError(f"SSID {name!r} must be 1 to 32 bytes long")
        spec = spec or {}
        extra = sorted(set(spec) - {"network", "hidden", "bands", "security"})
        if extra:
            raise ConfigError(f"{where} has unknown key(s) {', '.join(extra)}; its VLAN comes "
                              "from its network, never from the SSID")
        vlan = network_vlan(networks, spec.get("network"), f"{where}.network")
        bands = [str(b) for b in spec.get("bands") or ap["bands"]]
        for band in bands:
            if band not in BANDS:
                raise ConfigError(f"{where} lists band {band!r}; use {', '.join(BANDS)}")
            if band not in ap["bands"]:
                raise ConfigError(f"{where} lists band {band}, which this AP does not have "
                                  f"(it has {', '.join(ap['bands'])})")
        security = str(spec.get("security") or "wpa2-wpa3")
        if security not in SECURITY:
            raise ConfigError(f"{where} has security {security!r}; use {', '.join(SECURITY)}")
        if security != "wpa2" and not ap["wpa3"]:
            raise ConfigError(f"{where}: this AP's firmware lacks WPA3; use security wpa2")
        if security == "wpa3":
            raise ConfigError(f"{where}: this AP offers WPA3 only together with WPA2; use "
                              "security wpa2-wpa3 or wpa2")
        phrase = passphrases.get(name)
        if phrase is not None and not 8 <= len(phrase) <= 63:
            raise ConfigError(f"{where}: the stored passphrase must be 8 to 63 characters")
        hidden = spec.get("hidden", False)
        if not isinstance(hidden, bool):
            raise ConfigError(f"{where}.hidden must be true or false")
        want["ssids"][name] = {"vlan": vlan, "hidden": hidden,
                               "bands": [b for b in BANDS if b in bands],
                               "security": security, "passphrase": phrase}
    used = {b for ssid in want["ssids"].values() for b in ssid["bands"]}
    want["radios"] = {b: b in used for b in ap["bands"]}
    return want


def diff(want: dict, state: dict) -> list[dict]:
    """Each difference as {section, describe, op, ...}; the AP's `state` is {identity, ssids}."""
    out = []
    if want["identity"] is not None and want["identity"] != state["identity"]:
        out.append({"section": "identity", "op": "name", "value": want["identity"],
                    "describe": f"identity: {state['identity']!r} -> {want['identity']!r}"})
    if want["ssids"] is None:
        return out
    for band, on in want["radios"].items():
        if state["radios"].get(band) != on:
            out.append({"section": "radio", "op": "radio", "band": band, "on": on,
                        "describe": f"radio {band}: {'on' if state['radios'].get(band) else 'off'}"
                                    f" -> {'on' if on else 'off'}"})
    for name, ssid in want["ssids"].items():
        have = state["ssids"].get(name)
        if have is None:
            out.append({"section": "ssid", "op": "add", "name": name, "ssid": ssid,
                        "describe": f"ssid {name}: add on VLAN {ssid['vlan']}"
                                    + (", passphrase: generate and store"
                                       if ssid["passphrase"] is None else "")})
            continue
        parts = []
        for key in ("vlan", "hidden", "bands", "security"):
            if have[key] != ssid[key]:
                parts.append(f"{key} {have[key]} -> {ssid[key]}")
        if ssid["passphrase"] is None:
            parts.append("passphrase: generate and store")
        elif have["passphrase"] != ssid["passphrase"]:
            parts.append("passphrase differs")
        if parts:
            out.append({"section": "ssid", "op": "set", "name": name, "ssid": ssid,
                        "describe": f"ssid {name}: " + ", ".join(parts)})
    for name in state["ssids"]:
        if name not in want["ssids"]:
            out.append({"section": "ssid", "op": "remove", "name": name,
                        "describe": f"ssid {name}: remove"})
    return out


def read_security(row: dict) -> str:
    """The security word of one SSID row the AP returned (securityMode, psk_version)."""
    if int(row["securityMode"]) == 0:
        return "open"
    if int(row["securityMode"]) != 3:
        return "enterprise"
    return {2: "wpa2", 4: "wpa2-wpa3"}.get(int(row["psk_version"]), f"psk-version-{row['psk_version']}")


def merge_rows(rows: dict) -> dict:
    """The AP's per-radio SSID rows ({band: [row]}) as {name: ssid} for `diff`. A setting that
    differs between an SSID's bands is kept as 'a/b' so the difference is listed."""
    out: dict = {}
    for band, band_rows in rows.items():
        for row in band_rows:
            one = {"vlan": int(row["vlanid"]), "hidden": not int(row["ssidbcast"]),
                   "security": read_security(row), "passphrase": row.get("psk_key", "")}
            have = out.setdefault(row["ssidname"], {"bands": [], "seen": []})
            have["bands"].append(band)
            have["seen"].append(one)
    for have in out.values():
        for key in ("vlan", "hidden", "security", "passphrase"):
            values = [o[key] for o in have["seen"]]
            have[key] = values[0] if all(v == values[0] for v in values) else "/".join(map(str, values))
        have["bands"] = [b for b in BANDS if b in have["bands"]]
        del have["seen"]
    return out
