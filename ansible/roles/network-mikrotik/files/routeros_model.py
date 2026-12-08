"""RouterOS 7 desired-state model: config sections, differences and the management-path guard.

Pure functions, no I/O; routeros.py reads the switch and applies what this module plans.

A device entry (config/infrastructure.yml `network_devices.<name>`) declares sections. Each
compiles to one or more RouterOS menus:

  singleton  one property set (`/system identity`): declared properties must match.
  fixed      items the switch owns (`/ip service`, `/interface ethernet`): each declared
             item must exist and its declared properties must match; nothing is added or
             removed.
  list       items homelab-infra owns (`/interface bridge port`): each declared item exists
             with its declared properties, and every other static item is removed.

Properties a section does not declare keep their current values. Sections the entry does
not declare are never read for differences and never changed. VLAN IDs come only from the
networks in config/proxmox.yml, named by their key; an entry that writes a VLAN ID itself
is refused.
"""

from __future__ import annotations

import ipaddress

# Menus a named section owns, in apply order. Removals run in the reverse order.
SECTION_ORDER = (
    "ethernet", "bridges", "ports", "vlans", "management_interfaces",
    "management_addresses", "management_routes", "services", "identity", "clock",
    "ntp_client", "ntp_servers",
)
NAMED_PATHS = {
    "/interface ethernet", "/interface bridge", "/interface bridge port",
    "/interface bridge vlan", "/interface vlan", "/ip address", "/ip route", "/ip service",
    "/system identity", "/system clock", "/system ntp client", "/system ntp client servers",
}
# `menus:` passes other menus through. These are refused there: they decide who reaches
# the switch, or belong to the rollback itself, so only a named section or nobody sets them.
DENIED_MENU_PREFIXES = (
    "/ip firewall", "/ipv6 firewall", "/interface bridge filter", "/interface bridge nat",
    "/interface ethernet switch rule", "/interface ethernet switch vlan",
    "/interface ethernet switch port", "/user", "/ip ssh", "/system backup",
    "/system scheduler", "/system script", "/file", "/system reset-configuration",
)
VLAN_ID_PROPERTIES = {"vlan-ids", "vlan-id", "pvid"}

# Properties whose change on an item in the management path can cut the runner off.
RISKY = {
    "/interface bridge": {"disabled", "name", "vlan-filtering", "pvid", "frame-types",
                          "ingress-filtering", "ether-type"},
    "/interface bridge port": {"disabled", "interface", "bridge", "pvid", "frame-types",
                               "ingress-filtering", "tag-stacking", "horizon"},
    "/interface ethernet": {"disabled", "name", "speed", "auto-negotiation", "advertise",
                            "fec-mode"},
    "/ip service": {"disabled", "port", "address", "vrf"},
}


class ConfigError(ValueError):
    """The device entry cannot be compiled; nothing was read or changed."""


def effective_networks(networks: dict) -> dict:
    """Each named network merged over `default`, the way tasks/network/generate-ip.yml does."""
    default = networks.get("default") or {}
    return {name: {**default, **(value or {})} for name, value in networks.items()}


def network_vlan(networks: dict, name, where: str) -> int:
    if not isinstance(name, str):
        raise ConfigError(f"{where} is {name!r}; VLAN IDs come from networks: in "
                          "config/proxmox.yml, so name the network by its key")
    if name not in networks:
        raise ConfigError(f"{where} names network {name!r}, which networks: in "
                          "config/proxmox.yml does not declare")
    vlan = networks[name].get("vlan")
    if not isinstance(vlan, int) or isinstance(vlan, bool) or not 1 <= vlan <= 4094:
        raise ConfigError(f"{where} names network {name!r}, which has no vlan between 1 and "
                          "4094 in config/proxmox.yml")
    return vlan


def _props(value, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a mapping of RouterOS properties")
    for key in value:
        if key in VLAN_ID_PROPERTIES:
            raise ConfigError(f"{where} sets {key}; VLAN IDs come from networks: in "
                              "config/proxmox.yml, named by their key")
    return dict(value)


def _section(name, path, kind, items=None, props=None, key=("name",), exact=True):
    return {"name": name, "path": path, "kind": kind, "items": items or [],
            "props": props or {}, "key": tuple(key), "exact": exact}


def compile_sections(device: dict, networks: dict) -> list[dict]:
    nets = effective_networks(networks)
    secs = []
    if "ethernet" in device:
        items = [{"name": n, **_props(p, f"ethernet.{n}")} for n, p in device["ethernet"].items()]
        secs.append(_section("ethernet", "/interface ethernet", "fixed", items))
    if "bridges" in device:
        items = [{"name": n, **_props(p, f"bridges.{n}")} for n, p in device["bridges"].items()]
        secs.append(_section("bridges", "/interface bridge", "list", items))
    if "ports" in device:
        items = []
        for iface, raw in device["ports"].items():
            raw = dict(raw or {})
            network = raw.pop("pvid", None)
            item = {"interface": iface, "bridge": "bridge", **_props(raw, f"ports.{iface}")}
            if network is not None:
                item["pvid"] = network_vlan(nets, network, f"ports.{iface}.pvid")
            items.append(item)
        secs.append(_section("ports", "/interface bridge port", "list", items, key=("interface",)))
    if "vlans" in device:
        items = []
        for network, raw in device["vlans"].items():
            raw = _props(raw, f"vlans.{network}")
            item = {"bridge": raw.pop("bridge", "bridge"),
                    "vlan-ids": network_vlan(nets, network, f"vlans.{network}")}
            for field in ("tagged", "untagged"):
                item[field] = sorted(str(v) for v in raw.pop(field, []) or [])
            items.append({**item, **raw})
        secs.append(_section("vlans", "/interface bridge vlan", "list", items,
                             key=("bridge", "vlan-ids")))
    if "management" in device:
        secs += _management(device, nets)
    if "services" in device:
        items = [{"name": n, **_props(p, f"services.{n}")} for n, p in device["services"].items()]
        secs.append(_section("services", "/ip service", "fixed", items))
    if "identity" in device:
        secs.append(_section("identity", "/system identity", "singleton",
                             props={"name": str(device["identity"])}))
    if "clock" in device:
        secs.append(_section("clock", "/system clock", "singleton",
                             props=_props(device["clock"], "clock")))
    if "ntp_client" in device:
        raw = _props(device["ntp_client"], "ntp_client")
        servers = raw.pop("servers", None)
        secs.append(_section("ntp_client", "/system ntp client", "singleton", props=raw))
        if servers is not None:
            secs.append(_section("ntp_servers", "/system ntp client servers", "list",
                                 [{"address": str(s)} for s in servers], key=("address",)))
    for path, spec in (device.get("menus") or {}).items():
        secs.append(_menu(path, spec))
    return secs


def _management(device: dict, nets: dict) -> list[dict]:
    mgmt = device["management"] or {}
    network = mgmt.get("network")
    vlan = network_vlan(nets, network, "management.network")
    net = nets[network]
    try:
        cidr = ipaddress.ip_network(str(net.get("cidr")), strict=False)
        address = ipaddress.ip_address(str(device.get("address")))
        gateway = ipaddress.ip_address(str(net.get("gateway")))
    except ValueError as exc:
        raise ConfigError(f"management.network {network!r}: {exc}") from exc
    if address not in cidr:
        raise ConfigError(f"address {address} is outside management network {network!r} ({cidr})")
    iface = str(mgmt.get("interface") or f"vlan{vlan}")
    bridge = str(mgmt.get("bridge") or "bridge")
    return [
        _section("management_interfaces", "/interface vlan", "list",
                 [{"name": iface, "interface": bridge, "vlan-id": vlan}]),
        _section("management_addresses", "/ip address", "list",
                 [{"address": f"{address}/{cidr.prefixlen}", "interface": iface}],
                 key=("address",)),
        _section("management_routes", "/ip route", "list",
                 [{"dst-address": "0.0.0.0/0", "gateway": str(gateway)}], key=("dst-address",)),
    ]


def _menu(path: str, spec) -> dict:
    where = f"menus.{path!r}"
    if not isinstance(path, str) or not path.startswith("/"):
        raise ConfigError(f"{where}: a menu is a RouterOS path such as /interface ethernet switch qos")
    if path in NAMED_PATHS:
        raise ConfigError(f"{where}: use the named section for {path}")
    if path == "/interface ethernet switch" or path.startswith(DENIED_MENU_PREFIXES):
        raise ConfigError(f"{where}: {path} decides who reaches the switch or belongs to the "
                          "rollback, so homelab-infra does not pass it through")
    if not isinstance(spec, dict):
        raise ConfigError(f"{where} must be a mapping with set: or items:")
    if "set" in spec:
        return _section(f"menus {path}", path, "singleton", props=_props(spec["set"], where))
    key = spec.get("key", "name")
    key = (key,) if isinstance(key, str) else tuple(key)
    items = [_props(item, where) for item in spec.get("items") or []]
    for item in items:
        if any(k not in item for k in key):
            raise ConfigError(f"{where}: every item needs its key {', '.join(key)}")
    kind = "fixed" if spec.get("add") is False else "list"
    return _section(f"menus {path}", path, kind, items, key=key)


def norm(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(sorted(norm(v) for v in value))
    text = str(value).strip()
    return {"true": "yes", "false": "no"}.get(text, text)


def same(declared, current) -> bool:
    if isinstance(declared, (list, tuple)):
        if isinstance(current, str):
            current = [c for c in current.split(",") if c]
        elif not isinstance(current, (list, tuple)):
            current = [] if current is None else [current]
        return norm(declared) == norm(current)
    return norm(declared) == norm(current)


def static_items(items) -> list[dict]:
    return [i for i in items or [] if norm(i.get("dynamic")) != "yes"]


def _key(item: dict, key: tuple) -> tuple:
    return tuple(norm(item.get(k)) for k in key)


def _label(sec: dict, item: dict) -> str:
    if sec["kind"] == "singleton":
        return sec["name"]
    return f"{sec['name']} " + " ".join(norm(item.get(k)) for k in sec["key"])


def diff(sections: list[dict], current: dict) -> list[dict]:
    """Changes that make the switch match the declared sections; `current` maps path to items."""
    changes = []
    for sec in sections:
        path = sec["path"]
        if sec["kind"] == "singleton":
            cur = current.get(path) or {}
            delta = {k: v for k, v in sec["props"].items() if not same(v, cur.get(k))}
            if delta:
                changes.append({"section": sec["name"], "path": path, "action": "set",
                                "label": sec["name"], "props": delta,
                                "before": {k: cur.get(k) for k in delta}, "item": cur})
            continue
        items = current.get(path) or []
        if sec["kind"] == "list":
            items = static_items(items)
        index = {_key(i, sec["key"]): i for i in items}
        declared = set()
        for item in sec["items"]:
            k = _key(item, sec["key"])
            declared.add(k)
            cur = index.get(k)
            if cur is None:
                if sec["kind"] == "fixed":
                    raise ConfigError(f"{_label(sec, item)}: the switch has no such item to set")
                changes.append({"section": sec["name"], "path": path, "action": "add",
                                "label": _label(sec, item), "props": item, "before": {},
                                "item": {}})
                continue
            delta = {p: v for p, v in item.items() if not same(v, cur.get(p))}
            if delta:
                changes.append({"section": sec["name"], "path": path, "action": "set",
                                "label": _label(sec, item), "id": cur.get(".id"), "props": delta,
                                "before": {p: cur.get(p) for p in delta}, "item": cur})
        if sec["kind"] == "list" and sec["exact"]:
            for k, cur in index.items():
                if k not in declared:
                    changes.append({"section": sec["name"], "path": path, "action": "remove",
                                    "label": _label(sec, cur), "id": cur.get(".id"),
                                    "props": {}, "before": {}, "item": cur})
    return changes


def describe(change: dict) -> str:
    if change["action"] == "add":
        props = " ".join(f"{k}={norm(v)}" for k, v in change["props"].items())
        return f"{change['label']}: add {props}"
    if change["action"] == "remove":
        return f"{change['label']}: remove (not in config)"
    parts = [f"{k} {norm(change['before'].get(k)) or '(unset)'} -> {norm(v)}"
             for k, v in change["props"].items()]
    return f"{change['label']}: set " + ", ".join(parts)


def ordered(changes: list[dict]) -> list[dict]:
    """Adds and sets in section order, then removals in reverse section order."""
    def rank(c):
        name = c["section"]
        return SECTION_ORDER.index(name) if name in SECTION_ORDER else len(SECTION_ORDER)
    keep = sorted((c for c in changes if c["action"] != "remove"), key=rank)
    drop = sorted((c for c in changes if c["action"] == "remove"), key=rank, reverse=True)
    return keep + drop


# ── Management path ───────────────────────────────────────────────────────────────────

def _ip_in(addr, cidr) -> bool:
    try:
        return ipaddress.ip_address(str(addr)) in ipaddress.ip_network(str(cidr), strict=False)
    except ValueError:
        return False


def management_path(address: str, runner: str, tables: dict) -> dict:
    """What the runner's traffic to `address` uses on the switch, read from its tables.

    tables: /ip address, /interface vlan, /interface bridge, /interface bridge port,
    /ip route, /ip arp and /interface bridge host, each a list of items.
    """
    path = {"address": address, "runner": runner, "interface": None, "bridge": None,
            "vid": None, "ports": None, "routes": [], "notes": []}
    for entry in tables.get("/ip address") or []:
        if str(entry.get("address", "")).split("/")[0] == address:
            path["interface"] = entry.get("interface")
            path["network"] = str(ipaddress.ip_network(entry["address"], strict=False))
    if path["interface"] is None:
        path["notes"].append(f"no interface holds {address}; every port is treated as the path")
        return path
    vlans = {v.get("name"): v for v in tables.get("/interface vlan") or []}
    bridges = {b.get("name"): b for b in tables.get("/interface bridge") or []}
    if path["interface"] in vlans:
        vlan = vlans[path["interface"]]
        path["bridge"], path["vid"] = vlan.get("interface"), norm(vlan.get("vlan-id"))
    elif path["interface"] in bridges:
        path["bridge"] = path["interface"]
        path["vid"] = norm(bridges[path["interface"]].get("pvid") or 1)
    else:
        path["ports"] = {path["interface"]}
    # The next hop toward the runner: the runner itself on the management network, else
    # the gateway of the most specific active route that covers it.
    on_net = _ip_in(runner, path.get("network", ""))
    hop = runner if on_net else None
    best = -1
    for route in tables.get("/ip route") or []:
        dst = route.get("dst-address")
        if not _ip_in(runner, dst):
            continue
        if norm(route.get("dynamic")) != "yes":
            path["routes"].append(dst)
        if on_net or norm(route.get("active")) not in ("yes", ""):
            continue
        length = ipaddress.ip_network(dst, strict=False).prefixlen
        gateway = str(route.get("gateway") or "").split("%")[0]
        if gateway and length > best:
            best, hop = length, gateway
    if path["ports"] is None and path["bridge"]:
        macs = {str(a.get("mac-address", "")).upper() for a in tables.get("/ip arp") or []
                if a.get("address") == hop and a.get("mac-address")}
        ports = set()
        for host in tables.get("/interface bridge host") or []:
            if str(host.get("mac-address", "")).upper() not in macs:
                continue
            if host.get("vid") is not None and norm(host.get("vid")) != path["vid"]:
                continue
            port = host.get("on-interface") or host.get("interface")
            if port and port != path["bridge"]:
                ports.add(port)
        if ports:
            path["ports"] = ports
        else:
            path["notes"].append(f"the port toward {hop or 'the runner'} is not in the bridge "
                                 "host table; every port is treated as the path")
    return path


def _membership(item: dict) -> dict:
    """Each member of a bridge VLAN entry and how it carries the VLAN: tagged or untagged."""
    found = {}
    for field in ("untagged", "tagged"):
        value = item.get(field)
        if isinstance(value, str):
            value = [v for v in value.split(",") if v]
        for member in value or []:
            found[str(member)] = field
    return found


def guard(changes: list[dict], path: dict) -> list[str]:
    """Each planned change that would alter the runner's way to the management address."""
    refused = []
    ports = path["ports"]  # None: unknown, so every port counts

    def on_path(port) -> bool:
        return ports is None or port in ports

    for change in changes:
        p, action, item, props = change["path"], change["action"], change["item"], change["props"]
        touched = set(props) if action == "set" else set()
        reason = None
        if p == "/interface vlan":
            name = item.get("name") or props.get("name")
            if action != "add" and name == path["interface"]:
                reason = f"it changes management interface {name}"
        elif p == "/ip address":
            addr = str((item or props).get("address", "")).split("/")[0]
            if addr == path["address"]:
                reason = f"it changes the management address {path['address']}"
        elif p == "/ip route":
            dst = (item or props).get("dst-address")
            if dst and (_ip_in(path["runner"], dst) or dst in path["routes"]):
                reason = f"it changes route {dst}, which carries the runner's traffic"
        elif p == "/interface bridge":
            if item.get("name") == path["bridge"] and (action == "remove" or touched & RISKY[p]):
                reason = f"it changes management bridge {path['bridge']}"
        elif p == "/interface bridge port":
            if action != "add" and on_path(item.get("interface")) and (
                    action == "remove" or touched & RISKY[p]):
                reason = f"it changes port {item.get('interface')}, which carries management"
        elif p == "/interface bridge vlan":
            reason = _vlan_reason(change, path, on_path)
        elif p == "/interface ethernet":
            if on_path(item.get("name")) and touched & RISKY[p]:
                reason = f"it changes ethernet {item.get('name')}, which carries management"
        elif p == "/ip service":
            if item.get("name") == "ssh" and touched & RISKY[p]:
                reason = "it changes the SSH service the runner logs in through"
        if reason:
            refused.append(f"{describe(change)} — {reason}")
    return refused


def _vlan_reason(change: dict, path: dict, on_path) -> str | None:
    if change["action"] == "add" or path["vid"] is None:
        return None
    item = change["item"]
    ids = {norm(v) for v in (item.get("vlan-ids") if isinstance(item.get("vlan-ids"), list)
                             else str(item.get("vlan-ids", "")).split(","))}
    if path["vid"] not in ids or item.get("bridge") != path["bridge"]:
        return None
    if change["action"] == "remove":
        return f"it removes management VLAN {path['vid']}"
    if {"vlan-ids", "bridge"} & set(change["props"]):
        return f"it moves management VLAN {path['vid']}"
    if "disabled" in change["props"] and norm(change["props"]["disabled"]) == "yes":
        return f"it disables management VLAN {path['vid']}"
    before, after = _membership(item), _membership({**item, **change["props"]})
    moved = sorted(m for m, how in before.items()
                   if (m == path["bridge"] or on_path(m)) and after.get(m) != how)
    if moved:
        return "it changes how " + ", ".join(
            f"{m} carries management VLAN {path['vid']} ({before[m]} -> "
            f"{after.get(m, 'not a member')})" for m in moved)
    return None
