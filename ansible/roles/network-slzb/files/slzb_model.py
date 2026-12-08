"""What an SMLIGHT SLZB-MR3U entry declares, what the coordinator reports, and their difference.

Entry (network_devices.<name>, kind: slzb), keys beyond the shared address and managed:
  network        the networks: key the coordinator sits on; its address must lie in that cidr
  firmware       the pinned SLZB-OS version, e.g. v3.4.7 (a stable release by default)
  zigbee_mode    radio 0 (EFR32MG24): coordinator (default) or router
  thread         true runs the on-device OpenThread Border Router on radio 1 (CC2674P10);
                 absent or false leaves radio 1 alone
  http_port      the coordinator's web and API port (default 80)

Everything here is pure: slzb.py talks to the device and calls these functions.
"""

from __future__ import annotations

import ipaddress
import re

ZB_TYPES = {"coordinator": 0, "router": 1, "thread": 2, "otbr": 8}
ZB_NAMES = {v: k for k, v in ZB_TYPES.items()}
FIRMWARE = re.compile(r"^v\d+\.\d+\.\d+(\.dev\d+)?$")
# The CC2674P10 needs this radio firmware for the on-device border router (SLZB-OS's own check).
OTBR_MIN_CC_VERSION = 20260304
THREAD_TYPES = (ZB_TYPES["thread"], ZB_TYPES["otbr"])


class ConfigError(Exception):
    pass


def compile_desired(device: dict, networks: dict, default_firmware: str) -> dict:
    name = device.get("network")
    if not isinstance(name, str) or name in ("", "default") or name not in networks:
        raise ConfigError(f"network {name!r} must be a key under networks:, other than default")
    net = {**(networks.get("default") or {}), **(networks[name] or {})}
    try:
        cidr = ipaddress.ip_network(str(net.get("cidr")), strict=False)
        address = ipaddress.ip_address(str(device.get("address")))
    except ValueError as exc:
        raise ConfigError(f"network {name} needs a cidr and the entry an IPv4 address: {exc}")
    if address not in cidr:
        raise ConfigError(f"address {address} is not in network {name} ({cidr})")
    firmware = str(device.get("firmware") or default_firmware)
    if not FIRMWARE.match(firmware):
        raise ConfigError(f"firmware {firmware!r} must look like v3.4.7")
    zigbee = str(device.get("zigbee_mode") or "coordinator")
    if zigbee not in ("coordinator", "router"):
        raise ConfigError("zigbee_mode must be coordinator or router")
    thread = device.get("thread", False)
    if not isinstance(thread, bool):
        raise ConfigError("thread must be true or false")
    return {"address": str(address), "network": name, "cidr": str(cidr), "firmware": firmware,
            "zigbee_mode": ZB_TYPES[zigbee], "thread": thread}


def parse_state(info: dict, network_page: dict) -> dict:
    """info is /ha_info's `Info`; network_page is `respValuesArr` of api2 page 2."""
    radios = [{"type": int(r.get("zb_type", -1)), "hw": r.get("zb_hw", ""),
               "version": int(r.get("zb_version") or 0)} for r in info.get("radios", [])]
    return {"version": str(info.get("sw_version", "")), "ip": str(info.get("device_ip", "")),
            "dhcp": str(network_page.get("dhcpE", "")).lower() == "true", "radios": radios}


def same_version(a: str, b: str) -> bool:
    return a.strip().lstrip("v") == b.strip().lstrip("v")


def diff(want: dict, state: dict) -> list[dict]:
    changes = []
    if state["ip"] != want["address"]:
        changes.append({"section": "address", "refuse": True, "describe":
                        f"address: the coordinator reports {state['ip']}, the entry says "
                        f"{want['address']} (set the DHCP reservation; the job never moves it)"})
    if not state["dhcp"]:
        changes.append({"section": "network", "refuse": True, "describe":
                        "ethernet addressing is static; the job leaves it, because "
                        "turning DHCP on can move the address the runner uses"})
    if not same_version(state["version"], want["firmware"]):
        changes.append({"section": "firmware", "describe":
                        f"firmware: installed {state['version']}, pinned {want['firmware']}"})
    radios = state["radios"]
    if not radios:
        raise ConfigError("the coordinator reports no radios")
    if radios[0]["type"] != want["zigbee_mode"]:
        changes.append({"section": "radio", "idx": 0, "mode": want["zigbee_mode"], "describe":
                        f"radio 0 ({radios[0]['hw']}): mode {ZB_NAMES.get(radios[0]['type'], radios[0]['type'])}"
                        f", want {ZB_NAMES[want['zigbee_mode']]}"})
    if want["thread"]:
        if len(radios) < 2:
            raise ConfigError("thread: true needs a coordinator with a second radio")
        if radios[1]["type"] != ZB_TYPES["otbr"]:
            changes.append({"section": "radio", "idx": 1, "mode": ZB_TYPES["otbr"], "describe":
                            f"radio 1 ({radios[1]['hw']}): mode "
                            f"{ZB_NAMES.get(radios[1]['type'], radios[1]['type'])}, want otbr"})
    return changes


def thread_ready(radio: dict) -> bool:
    """Whether the radio already runs Thread firmware that can switch to the on-device router."""
    return radio["type"] in THREAD_TYPES and (
        "EFR" in radio["hw"] or radio["version"] >= OTBR_MIN_CC_VERSION)
