#!/usr/bin/env python3
"""Plan one Proxmox node's declared bridges (proxmox.node_network) against the node.

Usage: proxmox-node-network-plan.py < payload.json

The payload is a JSON object:
  node             the node name
  node_address     the address the runner reaches the node on (proxmox.nodes.<node>)
  entry            proxmox.node_network.nodes.<node>, as configured
  networks         the whole networks: mapping from config/proxmox.yml
  interfaces       `pvesh get /nodes/<node>/network --output-format json` from the node
  pending_changes  true when /etc/network/interfaces.new exists on the node
  rollback_armed   true when homelab-infra-net-rollback.timer is active on the node
  baseline         optional: `interfaces` as read before an apply, to report drift

It prints {node, changed, differences, refusals, commands, management_iface,
management_path, drift}. management_path is the interface carrying the node's address and
each VLAN parent beneath it (vmbr0.10, then vmbr0); every guard protects all of them.
`commands` are the pvesh argv lists that make the node match, ending with the network
reload; they only ever create or update a declared bridge's ports, VLAN-aware setting,
VLAN list and MTU, so no bridge is removed and no address or gateway is written. `drift`
lists every significant field that differs from `baseline` outside those four settings.
"""

import ipaddress
import json
import re
import sys


ROLLBACK_TIMER = "homelab-infra-net-rollback.timer"
BRIDGE_KEYS = ("ports", "vlan_aware", "mtu")
VLAN_LIST_KEYS = ("vlans", "vids", "vlan_ids", "bridge_vids", "bridge-vids", "vlan")
DEFAULT_MTU = 1500
MANAGED_FIELDS = ("bridge_ports", "bridge_vlan_aware", "bridge_vids", "mtu")
ADDRESS_FIELDS = (
    "address", "netmask", "cidr", "gateway",
    "address6", "netmask6", "cidr6", "gateway6", "method", "method6",
)
SIGNIFICANT_FIELDS = ADDRESS_FIELDS + MANAGED_FIELDS + (
    "type", "autostart", "slaves", "bond_mode", "vlan-raw-device", "vlan-id",
)
IFACE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,14}$")


def _fail(message):
    raise ValueError(message)


def effective_networks(networks):
    """Each network after networks.default inheritance, as generate-ip.yml resolves it."""
    if networks is None:
        return {}
    if not isinstance(networks, dict):
        _fail("networks must be a mapping")
    default = networks.get("default") or {}
    if not isinstance(default, dict):
        _fail("networks.default must be a mapping")
    result = {}
    for name, value in networks.items():
        value = value or {}
        if not isinstance(value, dict):
            _fail(f"networks.{name} must be a mapping")
        result[name] = value if name == "default" else {**default, **value}
    return result


def _vlan(value, name):
    if value is None or value == "":
        return 0
    try:
        vlan = int(value)
    except (TypeError, ValueError):
        _fail(f"networks.{name}.vlan must be a number")
    if vlan < 0 or vlan > 4094:
        _fail(f"networks.{name}.vlan must be 0-4094")
    return vlan


def bridge_vlans(networks, bridge):
    """The VLAN of every network whose effective bridge is `bridge`, 0 and absent excluded."""
    vlans = set()
    for name, network in effective_networks(networks).items():
        if network.get("bridge") == bridge:
            vlan = _vlan(network.get("vlan"), name)
            if vlan:
                vlans.add(vlan)
    return sorted(vlans)


def parse_vids(value):
    """A live bridge_vids value ("2-4094", "10 20", "10,20-22") as a set of VLAN IDs."""
    if value is None or str(value).strip() == "":
        return set(range(2, 4095))
    vids = set()
    for item in re.split(r"[\s,;]+", str(value).strip()):
        if not item:
            continue
        if "-" in item:
            low, high = item.split("-", 1)
            vids.update(range(int(low), int(high) + 1))
        else:
            vids.add(int(item))
    return vids


def format_vids(vids):
    ordered = sorted(vids)
    if not ordered:
        return "none"
    spans = []
    start = prev = ordered[0]
    for vid in ordered[1:]:
        if vid == prev + 1:
            prev = vid
            continue
        spans.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = vid
    spans.append(str(start) if start == prev else f"{start}-{prev}")
    return " ".join(spans)


def _ports(value):
    if value is None or str(value).strip() in ("", "none"):
        return []
    return str(value).split()


def _truthy(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _mtu(value):
    return DEFAULT_MTU if value in (None, "") else int(value)


def _addresses(iface):
    found = set()
    for key in ("address", "address6", "cidr", "cidr6"):
        value = iface.get(key)
        if value:
            try:
                found.add(ipaddress.ip_address(str(value).split("/", 1)[0]))
            except ValueError:
                pass
    return found


def _vlan_parent(name, iface):
    """A VLAN interface's parent and VLAN ID (`vlan-raw-device`/`vlan-id`, else `<parent>.<id>`)."""
    parent, vid = iface.get("vlan-raw-device"), iface.get("vlan-id")
    if "." in name:
        base, _, suffix = name.rpartition(".")
        parent = parent or base
        vid = vid if vid not in (None, "") else (suffix if suffix.isdigit() else None)
    if iface.get("type") != "vlan" and "." not in name:
        return None, None
    try:
        return parent or None, int(vid) if vid not in (None, "") else None
    except (TypeError, ValueError):
        return parent or None, None


def management_path(live, iface_name):
    """The interfaces the management address depends on, from the one carrying it down
    through each VLAN parent, as {name: VLAN ID its child needs on it, or None}, and the
    name of a link that cannot be resolved (or None)."""
    path, name, needs = {}, iface_name, None
    while name is not None and name not in path:
        iface = live.get(name)
        if iface is None:
            return path, name
        path[name] = needs
        parent, vid = _vlan_parent(name, iface)
        if parent is None and (iface.get("type") == "vlan" or "." in name):
            return path, name
        if parent is not None and vid is None:
            return path, name
        name, needs = parent, vid
    return path, None


def _desired(node, bridge, spec, networks, refusals):
    label = f"proxmox.node_network.nodes.{node}.bridges.{bridge}"
    if not IFACE_NAME.match(str(bridge)):
        refusals.append(f"{label}: {bridge!r} is not a valid interface name")
        return None
    if not isinstance(spec, dict):
        refusals.append(f"{label} must be a mapping with ports, vlan_aware and mtu")
        return None
    own_list = [key for key in VLAN_LIST_KEYS if key in spec]
    if own_list:
        refusals.append(
            f"{label} declares its own VLAN list ({', '.join(own_list)}); a bridge's VLANs "
            f"come only from networks: entries whose bridge is {bridge}"
        )
        return None
    unknown = sorted(set(spec) - set(BRIDGE_KEYS))
    if unknown:
        refusals.append(f"{label} has unknown keys: {', '.join(unknown)}")
        return None
    ports = spec.get("ports")
    if not isinstance(ports, list) or not all(isinstance(p, str) and p for p in ports):
        refusals.append(f"{label}.ports must be a list of interface names (may be empty)")
        return None
    if len(set(ports)) != len(ports):
        refusals.append(f"{label}.ports lists an interface twice")
        return None
    vlan_aware = spec.get("vlan_aware", False)
    if not isinstance(vlan_aware, bool):
        refusals.append(f"{label}.vlan_aware must be true or false")
        return None
    mtu = spec.get("mtu", DEFAULT_MTU)
    if isinstance(mtu, bool) or not isinstance(mtu, int) or not 1280 <= mtu <= 65520:
        refusals.append(f"{label}.mtu must be a number from 1280 to 65520")
        return None
    vids = bridge_vlans(networks, bridge) if vlan_aware else []
    if vlan_aware and not vids:
        refusals.append(
            f"{label} is VLAN-aware, but no network under networks: carries a VLAN on "
            f"{bridge}; add one or set vlan_aware: false"
        )
        return None
    return {"ports": ports, "vlan_aware": vlan_aware, "mtu": mtu, "vids": vids}


def _bridge_args(desired, live):
    """pvesh arguments and difference text for one declared bridge."""
    args, deletes, differences = [], [], []
    live_ports = _ports(live.get("bridge_ports")) if live else []
    if not live or set(live_ports) != set(desired["ports"]):
        if desired["ports"]:
            args += ["--bridge_ports", " ".join(desired["ports"])]
        elif live:
            deletes.append("bridge_ports")
        if live:
            differences.append(
                f"ports {' '.join(live_ports) or 'none'} -> {' '.join(desired['ports']) or 'none'}"
            )
    live_aware = _truthy(live.get("bridge_vlan_aware")) if live else False
    if not live or live_aware != desired["vlan_aware"]:
        if desired["vlan_aware"]:
            args += ["--bridge_vlan_aware", "1"]
        elif live:
            deletes.append("bridge_vlan_aware")
        if live:
            differences.append(
                f"VLAN-aware {'on' if live_aware else 'off'} -> "
                f"{'on' if desired['vlan_aware'] else 'off'}"
            )
    if desired["vlan_aware"]:
        live_vids = parse_vids(live.get("bridge_vids")) if live else set()
        if not live or live_vids != set(desired["vids"]):
            args += ["--bridge_vids", " ".join(str(v) for v in desired["vids"])]
            if live:
                differences.append(
                    f"VLANs {format_vids(live_vids)} -> {format_vids(desired['vids'])}"
                )
    live_mtu = _mtu(live.get("mtu")) if live else None
    if live_mtu != desired["mtu"]:
        args += ["--mtu", str(desired["mtu"])]
        if live:
            differences.append(f"MTU {live_mtu} -> {desired['mtu']}")
    if deletes:
        args += ["--delete", ",".join(deletes)]
    return args, differences


def _significant(iface, skip=()):
    return {
        key: iface[key] for key in SIGNIFICANT_FIELDS
        if key in iface and key not in skip and iface[key] not in (None, "")
    }


def drift(baseline, interfaces, declared):
    """Every significant field that changed outside the declared bridges' managed four."""
    before = {i["iface"]: i for i in baseline}
    after = {i["iface"]: i for i in interfaces}
    changes = []
    for name in sorted(set(before) | set(after)):
        if name in declared:
            if name not in before:
                continue
            skip = MANAGED_FIELDS
        else:
            skip = ()
        if name not in after:
            changes.append(f"{name}: removed")
            continue
        if name not in before:
            changes.append(f"{name}: added")
            continue
        old, new = _significant(before[name], skip), _significant(after[name], skip)
        for key in sorted(set(old) | set(new)):
            if str(old.get(key)) != str(new.get(key)):
                changes.append(f"{name}: {key} changed")
    return changes


def plan(payload):
    node = payload["node"]
    if not isinstance(node, str) or not node:
        _fail("node must be a node name")
    entry = payload.get("entry") or {}
    if not isinstance(entry, dict):
        _fail(f"proxmox.node_network.nodes.{node} must be a mapping")
    bridges = entry.get("bridges") or {}
    if not isinstance(bridges, dict):
        _fail(f"proxmox.node_network.nodes.{node}.bridges must be a mapping")
    extra = sorted(set(entry) - {"bridges"})
    interfaces = payload.get("interfaces")
    if not isinstance(interfaces, list):
        _fail("interfaces must be the node's network list")
    live = {i["iface"]: i for i in interfaces if isinstance(i, dict) and i.get("iface")}
    networks = payload.get("networks") or {}

    refusals = []
    if extra:
        refusals.append(f"proxmox.node_network.nodes.{node} has unknown keys: {', '.join(extra)}")
    if payload.get("pending_changes"):
        refusals.append(
            f"{node} has pending network changes in /etc/network/interfaces.new; apply or "
            f"revert them on the node first"
        )
    if payload.get("rollback_armed"):
        refusals.append(
            f"{node}: {ROLLBACK_TIMER} from an earlier run is still armed; wait for it to "
            f"restore the saved configuration, or stop it after checking the node"
        )

    try:
        address = ipaddress.ip_address(str(payload.get("node_address", "")))
    except ValueError:
        address = None
    management = sorted(name for name, iface in live.items() if address in _addresses(iface))
    management_iface = management[0] if management else None
    if management_iface is None:
        refusals.append(
            f"{node}: no interface carries the management address from proxmox.nodes, so "
            f"the management bridge cannot be protected"
        )
        managed_path = {}
    else:
        # A management address on a VLAN interface (vmbr0.10) depends on its parent too.
        managed_path, unresolved = management_path(live, management_iface)
        if unresolved is not None:
            refusals.append(
                f"{node}: the management address on {management_iface} depends on "
                f"{unresolved}, whose parent interface or VLAN cannot be resolved; refusing "
                f"to change the node"
            )

    desired = {}
    for bridge, spec in bridges.items():
        result = _desired(node, bridge, spec, networks, refusals)
        if result is not None:
            desired[bridge] = result

    # Port ownership after the plan: declared bridges take their desired ports, every
    # other bridge and bond keeps its live members.
    owners = {}
    for name, iface in live.items():
        if name in desired:
            continue
        if iface.get("type") in ("bridge", "OVSBridge"):
            for port in _ports(iface.get("bridge_ports") or iface.get("ovs_ports")):
                owners.setdefault(port, []).append(name)
        if iface.get("type") in ("bond", "OVSBond"):
            for port in _ports(iface.get("slaves") or iface.get("ovs_bonds")):
                owners.setdefault(port, []).append(name)
    for bridge, want in desired.items():
        for port in want["ports"]:
            owners.setdefault(port, []).append(bridge)

    # A bridge that gives up a port goes first, so a port moving between two declared
    # bridges is never a member of both.
    def gives_up_ports(item):
        current = live.get(item[0]) or {}
        return 0 if set(_ports(current.get("bridge_ports"))) - set(item[1]["ports"]) else 1

    differences, commands = [], []
    for bridge, want in sorted(desired.items(), key=gives_up_ports):
        label = f"{node}/{bridge}"
        current = live.get(bridge)
        if current is not None and current.get("type") != "bridge":
            refusals.append(f"{label} exists on the node as a {current.get('type')}, not a bridge")
            continue
        blocked = False
        for port in want["ports"]:
            iface = live.get(port)
            if iface is None:
                refusals.append(f"{label}: port {port} does not exist on the node")
                blocked = True
                continue
            if iface.get("type") in ("bridge", "OVSBridge"):
                refusals.append(f"{label}: port {port} is a bridge")
                blocked = True
            if port in managed_path or _addresses(iface):
                refusals.append(
                    f"{label}: port {port} "
                    + ("carries the node's management address" if port in managed_path
                       else "carries an address")
                )
                blocked = True
            others = [o for o in owners.get(port, []) if o != bridge]
            if others:
                what = ", ".join(
                    f"{o} (the management bridge)" if o in managed_path else o
                    for o in others
                )
                refusals.append(f"{label}: port {port} is also a member of {what}")
                blocked = True
        if current is not None and bridge in managed_path:
            carries = ("carries the node's management address" if bridge == management_iface
                       else f"carries the node's management address through {management_iface}")
            if set(_ports(current.get("bridge_ports"))) != set(want["ports"]):
                refusals.append(
                    f"{label} {carries}; changing its ports "
                    f"({' '.join(_ports(current.get('bridge_ports'))) or 'none'} -> "
                    f"{' '.join(want['ports']) or 'none'}) is refused"
                )
                blocked = True
            needed = managed_path[bridge]
            if needed and want["vlan_aware"] and needed not in want["vids"]:
                refusals.append(
                    f"{label} {carries}; its VLAN list would drop management VLAN {needed} "
                    f"(no network under networks: carries it on {bridge})"
                )
                blocked = True
        if blocked:
            continue
        args, changes = _bridge_args(want, current)
        if current is None:
            summary = (
                f"ports {' '.join(want['ports']) or 'none'}, "
                f"VLAN-aware {'on' if want['vlan_aware'] else 'off'}, "
                + (f"VLANs {format_vids(want['vids'])}, " if want["vlan_aware"] else "")
                + f"MTU {want['mtu']}"
            )
            differences.append(f"{label}: absent -> create ({summary})")
            commands.append(
                ["pvesh", "create", f"/nodes/{node}/network", "--iface", bridge,
                 "--type", "bridge", "--autostart", "1"] + args
            )
        elif args:
            differences += [f"{label}: {change}" for change in changes]
            commands.append(
                ["pvesh", "set", f"/nodes/{node}/network/{bridge}", "--type", "bridge"] + args
            )
    if commands:
        commands.append(["pvesh", "set", f"/nodes/{node}/network"])

    result = {
        "node": node,
        "changed": bool(commands) and not refusals,
        "differences": differences,
        "refusals": refusals,
        "commands": commands if not refusals else [],
        "management_iface": management_iface,
        "management_path": list(managed_path),
        "drift": [],
    }
    if payload.get("baseline") is not None:
        result["drift"] = drift(payload["baseline"], interfaces, set(desired) | set(bridges))
    return result


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    try:
        payload = json.load(sys.stdin)
        print(json.dumps(plan(payload), sort_keys=True))
    except (ValueError, TypeError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
