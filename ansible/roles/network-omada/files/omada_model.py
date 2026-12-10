"""TP-Link Omada (JetStream) standalone-switch model: desired state, differences, guard.

Pure functions, no I/O; omada.py drives the switch's CLI and applies what this plans.

A device entry (config/infrastructure.yml `network_devices.<name>`, kind `omada`, mode
`standalone`) declares:

  identity     the switch's hostname
  ntp_client   {timezone: "UTC-06:00", servers: [primary, backup], interval_hours: 11}
  management   {network: <networks: key>}: the switch's own address is the entry's `address`
               on that network's VLAN, with the network's prefix and default gateway
  ports        "<type> 1/0/N": {pvid: <network>, tagged: [networks], untagged: [networks],
               poe: true|false}. A port that declares tagged or untagged has exactly that
               VLAN membership (VLAN 1 stays only if a network with VLAN 1 is named); a
               property a port leaves out keeps its value. A port not declared is never read or changed.

VLAN IDs come only from the networks in config/proxmox.yml, named by their key.

The commands and the running-config layout parsed here are the CLI manual's; those the lab
has not confirmed are listed in the role README.
"""

from __future__ import annotations

import ipaddress
import re

PORT = re.compile(r"^(two-gigabitEthernet|ten-gigabitEthernet|gigabitEthernet) \d+/\d+/\d+$")
KINDS = {"tagged", "untagged"}
FACTORY_PORT = {"member": {1: "untagged"}, "pvid": 1, "poe": True}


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


def compile_desired(device: dict, networks: dict) -> dict:
    """The entry as {identity, ntp, management, ports}; absent sections stay None / {}."""
    known = {"kind", "type", "mode", "address", "managed", "ssh_port", "ssh_host_key",
             "confirm_seconds", "identity", "ntp_client", "management", "ports",
             "controller", "site", "controller_address"}
    unknown = sorted(set(device) - known)
    if unknown:
        raise ConfigError(f"unknown key(s) {', '.join(unknown)} for kind omada")
    want = {"identity": None, "ntp": None, "management": None, "ports": {}}
    if device.get("identity") is not None:
        want["identity"] = str(device["identity"])
    ntp = device.get("ntp_client")
    if ntp is not None:
        servers = [str(s) for s in ntp.get("servers") or []]
        if not ntp.get("timezone") or len(servers) != 2:
            raise ConfigError("ntp_client needs timezone (e.g. UTC-06:00) and exactly two servers (primary, backup)")
        want["ntp"] = {"timezone": str(ntp["timezone"]), "servers": servers,
                       "interval": int(ntp.get("interval_hours", 11))}
    mgmt = device.get("management")
    if mgmt is not None:
        vlan = network_vlan(networks, mgmt.get("network"), "management.network")
        net = {**(networks.get("default") or {}), **(networks[mgmt["network"]] or {})}
        try:
            prefix = ipaddress.ip_network(net["cidr"], strict=False)
            ipaddress.ip_address(net["gateway"])
        except (KeyError, ValueError):
            raise ConfigError(f"network {mgmt['network']!r} needs a cidr and gateway for "
                              "management") from None
        want["management"] = {"vlan": vlan, "address": str(device["address"]),
                              "mask": str(prefix.netmask), "gateway": str(net["gateway"])}
    for name, spec in (device.get("ports") or {}).items():
        where = f"ports.{name}"
        spec = spec or {}
        if not PORT.match(name):
            raise ConfigError(f"{where}: name the port as the switch does, e.g. "
                              "'two-gigabitEthernet 1/0/1'")
        if set(spec) - {"pvid", "tagged", "untagged", "poe"}:
            raise ConfigError(f"{where}: only pvid, tagged, untagged and poe are allowed")
        member = {}
        for kind in ("tagged", "untagged"):
            for net in spec.get(kind) or []:
                member[network_vlan(networks, net, f"{where}.{kind}")] = kind
        if len(member) != len((spec.get("tagged") or []) + (spec.get("untagged") or [])):
            raise ConfigError(f"{where}: a VLAN is both tagged and untagged or listed twice")
        port = {"member": member, "pvid": None, "poe": None,
                "owns_member": "tagged" in spec or "untagged" in spec}
        if "pvid" in spec:
            port["pvid"] = network_vlan(networks, spec["pvid"], f"{where}.pvid")
        if "poe" in spec:
            if not isinstance(spec["poe"], bool):
                raise ConfigError(f"{where}.poe must be true or false")
            port["poe"] = spec["poe"]
        want["ports"][name] = port
    return want


def _vlan_list(text: str) -> list[int]:
    out = []
    for part in text.split(","):
        lo, _, hi = part.strip().partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def _port_names(kind: str, spec: str) -> list[str]:
    names = []
    for part in spec.split(","):
        part = part.strip()
        stack, slot, rest = part.split("/", 2)
        lo, _, hi = rest.partition("-")
        hi = hi.rsplit("/", 1)[-1] or lo
        names += [f"{kind} {stack}/{slot}/{n}" for n in range(int(lo), int(hi) + 1)]
    return names


def parse_config(text: str) -> dict:
    """Read `show running-config` output into the same shape compile_desired uses."""
    state = {"identity": None, "ntp": None, "mgmt_vlan": None, "address": None, "mask": None,
             "gateway": None, "vlans": set(), "ports": {}}
    scope, targets = None, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue  # the switch prints a blank line inside a port's block
        if line[0] in "#!":
            scope = None
            continue
        words = line.split()
        indented = raw[:1] in " \t"
        if not indented or words[0] in ("interface", "vlan"):
            scope, targets = None, []
            if words[0] == "hostname":
                state["identity"] = line.split(None, 1)[1].strip('"')
            elif words[:2] == ["system-time", "ntp"] and len(words) >= 5:
                # The switch prints `<tz> <server> [<server>] <hours>` and may follow it with
                # further servers; the declared pair and interval come before them.
                rest = words[3:]
                cut = next((i for i, w in enumerate(rest) if w.isdigit()), len(rest) - 1)
                state["ntp"] = {"timezone": words[2], "servers": rest[:cut],
                                "interval": int(rest[cut]) if rest[cut:cut + 1] and
                                rest[cut].isdigit() else 0}
            elif words[:3] == ["ip", "route", "0.0.0.0"] and len(words) >= 5:
                state["gateway"] = words[4]
            elif words[0] == "vlan" and len(words) == 2:
                state["vlans"].update(_vlan_list(words[1]))
            elif words[:2] == ["interface", "vlan"]:
                scope, targets = "mgmt", [int(words[2])]
            elif words[0] == "interface":
                rest = words[2:] if words[1] == "range" else words[1:]
                if len(rest) == 2:
                    scope = "port"
                    targets = _port_names(rest[0], rest[1])
                    for t in targets:
                        state["ports"].setdefault(t, {"member": {1: "untagged"}, "pvid": 1,
                                                      "poe": True})
            continue
        if scope == "mgmt":
            vlan = targets[0]
            if words[:2] == ["ip", "address"] and len(words) >= 4:
                state.update(mgmt_vlan=vlan, address=words[2], mask=words[3])
        elif scope == "port":
            for name in targets:
                port = state["ports"][name]
                if line.startswith("switchport pvid "):
                    port["pvid"] = int(words[2])
                elif (words[:4] == ["switchport", "general", "allowed", "vlan"]
                      and words[-1] in KINDS):
                    for vlan in _vlan_list(words[4]):
                        port["member"][vlan] = words[-1]
                elif words[:5] == ["no", "switchport", "general", "allowed", "vlan"]:
                    for vlan in _vlan_list(words[5]):
                        port["member"].pop(vlan, None)
                elif words[:4] == ["power", "inline", "supply", "disable"]:
                    port["poe"] = False
    return state


def diff(want: dict, state: dict) -> list[dict]:
    """Changes that make `state` match `want`: {section, describe, context, commands}."""
    out = []

    def add(section, describe, commands, context=None, **extra):
        out.append({"section": section, "describe": describe, "context": context,
                    "commands": commands, **extra})

    needed = set()
    mgmt = want["management"]
    if mgmt:
        needed.add(mgmt["vlan"])
    for port in want["ports"].values():
        needed |= set(port["member"]) | ({port["pvid"]} if port["pvid"] else set())
    for vlan in sorted(needed - state["vlans"] - {1}):
        add("vlans", f"vlan {vlan}: create", [], f"vlan {vlan}", vlan=vlan)
    if mgmt:
        if (state["mgmt_vlan"], state["address"], state["mask"]) != (
                mgmt["vlan"], mgmt["address"], mgmt["mask"]):
            add("management", f"management: set address {state['address']} on VLAN "
                f"{state['mgmt_vlan']} -> {mgmt['address']}/{mgmt['mask']} on VLAN "
                f"{mgmt['vlan']}",
                [f"ip address {mgmt['address']} {mgmt['mask']}"],
                f"interface vlan {mgmt['vlan']}", vlan=mgmt["vlan"], moved=True)
        if state["gateway"] != mgmt["gateway"]:
            add("management", f"management: set default gateway {state['gateway']} -> "
                f"{mgmt['gateway']}", [f"ip route 0.0.0.0 0.0.0.0 {mgmt['gateway']}"],
                moved=True)
    if want["identity"] is not None and state["identity"] != want["identity"]:
        add("identity", f"identity: set name {state['identity']} -> {want['identity']}",
            [f'hostname "{want["identity"]}"'])
    if want["ntp"] and state["ntp"] != want["ntp"]:
        n = want["ntp"]
        add("ntp_client", f"ntp_client: set {state['ntp']} -> {n}",
            [f"system-time ntp {n['timezone']} {' '.join(n['servers'])} {n['interval']}"])
    for name, port in sorted(want["ports"].items()):
        # A port at factory settings may have no stanza in the running configuration.
        have = state["ports"].get(name) or FACTORY_PORT
        ctx = f"interface {name}"
        for vlan, kind in sorted(port["member"].items()):
            if have["member"].get(vlan) != kind:
                add("ports", f"port {name}: set VLAN {vlan} "
                    f"{have['member'].get(vlan, 'absent')} -> {kind}",
                    [f"switchport general allowed vlan {vlan} {kind}"], ctx,
                    port=name, vlan=vlan, member=kind)
        if port["pvid"] is not None and have["pvid"] != port["pvid"]:
            add("ports", f"port {name}: set pvid {have['pvid']} -> {port['pvid']}",
                [f"switchport pvid {port['pvid']}"], ctx, port=name, pvid=port["pvid"])
        if port["poe"] is not None and have["poe"] != port["poe"]:
            word = "enable" if port["poe"] else "disable"
            add("ports", f"port {name}: set poe {'enabled' if have['poe'] else 'disabled'} -> "
                f"{word}d", [f"power inline supply {word}"], ctx, port=name, poe=port["poe"])
        for vlan in sorted(set(have["member"]) - set(port["member"])
                           if port["owns_member"] else []):
            add("ports", f"port {name}: remove VLAN {vlan} ({have['member'][vlan]})",
                [f"no switchport general allowed vlan {vlan}"], ctx, port=name, vlan=vlan,
                member=None, removal=True)
    rank = {"vlans": 0, "management": 1, "identity": 2, "ntp_client": 2, "ports": 3}
    out.sort(key=lambda c: (rank[c["section"]], c.get("removal", False)))
    return out


def guard(changes: list[dict], want: dict, state: dict) -> list[str]:
    """Reasons a change would cut the runner off; the runner's own port is unknown, so
    every port that carries the management VLAN counts."""
    refused = []
    mvlan = state["mgmt_vlan"]
    for c in changes:
        if c["section"] == "management" and state["address"] is not None:
            refused.append(f"{c['describe']} (the runner reaches the switch at its current "
                           "management address)")
        if c["section"] != "ports" or mvlan is None:
            continue
        have = state["ports"].get(c["port"]) or FACTORY_PORT
        if mvlan not in have["member"]:
            continue
        if c.get("removal") and c["vlan"] == mvlan:
            refused.append(f"{c['describe']}: management VLAN {mvlan} would leave a port "
                           "that carries it")
        elif c.get("vlan") == mvlan and c.get("member") and c["member"] != have["member"][mvlan]:
            refused.append(f"{c['describe']}: management VLAN {mvlan} would change tagging "
                           "on a port that carries it")
        elif "pvid" in c and have["pvid"] == mvlan and c["pvid"] != mvlan:
            # Untagged ingress is classified by PVID whatever the egress tagging is.
            refused.append(f"{c['describe']}: management VLAN {mvlan} is this port's PVID")
    return refused
