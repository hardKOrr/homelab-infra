"""Ruckus Unleashed access point model: desired SSIDs, ownership and difference.

Pure functions, no I/O; ruckus_ap.py reads the AP through aioruckus and applies what this
plans.

An entry (config/infrastructure.yml `network_devices.<name>`, kind `ruckus`) declares, beyond
address and managed:

  ssids   "<SSID name>": {network, hidden, security}. `network` is a networks: key and the
          SSID's VLAN (the WLAN's Access VLAN, `vlan-id`) is that network's `vlan`; `security`
          (default wpa2-wpa3) is wpa2, wpa2-wpa3 or wpa3; `hidden` (default false) hides the
          name. Each passphrase is the Vaultwarden field `ssid/<SSID name>`, passed in as
          `passphrases`. An entry without `ssids` leaves every WLAN alone.

Ownership: a WLAN whose description carries OWNER is the job's. The job adds WLANs with that
description, changes or removes only owned WLANs, and refuses the whole run when the entry
declares a name an unowned WLAN already uses. Every other WLAN is never changed.

The AP's management VLAN and address are never declared and never written.
"""

from __future__ import annotations

OWNER = "Owned by homelab-infra"
SECURITY = {"wpa2": "wpa2", "wpa2-wpa3": "wpa23-mixed", "wpa3": "wpa3"}  # entry -> encryption
KNOWN = {"kind", "address", "managed", "https_port", "tls_fingerprint", "ssids"}


class ConfigError(ValueError):
    """The device entry cannot be compiled; nothing was read or changed."""


def network_vlan(networks: dict, name, where: str) -> int:
    if not isinstance(name, str):
        raise ConfigError(f"{where} is {name!r}; VLAN IDs come from networks: in "
                          "config/proxmox.yml, so name the network by its key")
    if name not in networks:
        raise ConfigError(f"{where} names network {name!r}, which networks: in "
                          "config/proxmox.yml does not declare")
    merged = {**(networks.get("default") or {}), **(networks[name] or {})}
    vlan = merged.get("vlan")
    if not isinstance(vlan, int) or isinstance(vlan, bool) or not 1 <= vlan <= 4094:
        raise ConfigError(f"{where} names network {name!r}, which has no vlan between 1 and "
                          "4094 in config/proxmox.yml")
    return vlan


def compile_desired(device: dict, networks: dict, passphrases: dict) -> dict | None:
    """The entry's SSIDs as {name: {vlan, hidden, encryption, passphrase}}; None without ssids."""
    unknown = sorted(set(device) - KNOWN)
    if unknown:
        raise ConfigError(f"unknown key(s) {', '.join(unknown)} for kind ruckus")
    ssids = device.get("ssids")
    if ssids is None:
        return None
    if not isinstance(ssids, dict):
        raise ConfigError("ssids must be a mapping of SSID name to its settings")
    want = {}
    for name, spec in ssids.items():
        name = str(name)
        where = f"ssids.{name}"
        if not name or len(name.encode()) > 32:
            raise ConfigError(f"SSID {name!r} must be 1 to 32 bytes long")
        spec = spec or {}
        if not isinstance(spec, dict):
            raise ConfigError(f"{where} must be a mapping")
        extra = sorted(set(spec) - {"network", "hidden", "security"})
        if extra:
            raise ConfigError(f"{where} has unknown key(s) {', '.join(extra)}; its VLAN comes "
                              "from its network, never from the SSID")
        vlan = network_vlan(networks, spec.get("network"), f"{where}.network")
        security = str(spec.get("security") or "wpa2-wpa3")
        if security not in SECURITY:
            raise ConfigError(f"{where} has security {security!r}; use {', '.join(SECURITY)}")
        hidden = spec.get("hidden", False)
        if not isinstance(hidden, bool):
            raise ConfigError(f"{where}.hidden must be true or false")
        phrase = passphrases.get(name)
        if phrase is not None and not 8 <= len(phrase) <= 63:
            raise ConfigError(f"{where}: the stored passphrase must be 8 to 63 characters")
        want[name] = {"vlan": vlan, "hidden": hidden, "encryption": SECURITY[security],
                      "passphrase": phrase}
    return want


def firmware_tested(version: str, tested: list) -> bool:
    return str(version) in [str(v) for v in tested]


def owned(wlan: dict) -> bool:
    return OWNER in (wlan.get("description") or "")


def read_wlan(wlan: dict) -> dict:
    """One WLAN as aioruckus get_wlans returns it, reduced to what the model compares."""
    wpa = wlan.get("wpa") or {}
    return {"ssid": wlan.get("ssid", ""), "description": wlan.get("description") or "",
            "vlan": int(wlan.get("vlan-id") or 1),
            "hidden": str(wlan.get("close-system", "false")).lower() == "true",
            "encryption": wlan.get("encryption", ""),
            "passphrase": wpa.get("passphrase"), "sae": wpa.get("sae-passphrase")}


def clashes(want: dict, state: dict) -> list[str]:
    """The declared names an unowned WLAN already uses, as its name or its SSID."""
    taken = {}
    for name, have in state.items():
        if not owned(have):
            taken[name] = name
            taken.setdefault(have["ssid"], name)
    return sorted(n for n in want if n in taken)


def diff(want: dict | None, state: dict) -> list[dict]:
    """Each difference as {op, name, describe, ...}; `state` is {name: read_wlan(...)}."""
    if want is None:
        return []
    out = []
    for name, ssid in want.items():
        have = state.get(name)
        if have is None:
            out.append({"op": "add", "name": name, "ssid": ssid,
                        "describe": f"ssid {name}: add on VLAN {ssid['vlan']}"
                                    + (", passphrase: generate and store"
                                       if ssid["passphrase"] is None else "")})
            continue
        if not owned(have):
            continue  # refused by clashes() before any change
        parts = []
        for key in ("vlan", "hidden", "encryption"):
            if have[key] != ssid[key]:
                parts.append(f"{key} {have[key]} -> {ssid[key]}")
        if ssid["passphrase"] is None:
            parts.append("passphrase: generate and store")
        elif have["passphrase"] != ssid["passphrase"] or (
                ssid["encryption"] != "wpa2" and have["sae"] != ssid["passphrase"]):
            parts.append("passphrase differs")
        if parts:
            out.append({"op": "set", "name": name, "ssid": ssid,
                        "describe": f"ssid {name}: " + ", ".join(parts)})
    for name, have in state.items():
        if name not in want and owned(have):
            out.append({"op": "remove", "name": name, "describe": f"ssid {name}: remove"})
    return out


def patch(ssid: dict) -> dict:
    """The wlansvc attributes an owned WLAN is set to (aioruckus do_edit_wlan patch)."""
    return {"description": OWNER, "vlan-id": str(ssid["vlan"]),
            "close-system": "true" if ssid["hidden"] else "false",
            "encryption": ssid["encryption"]}
