"""Validation of the lab's router (`firewall.router`) and each network's `dhcp.range`.

config-doctor imports this module. ``report(where, key, message)`` records an ERROR.

A network's DHCP range is read from its own `networks.<name>.dhcp` entry and never
inherited from `networks.default`, exactly as tasks/network/generate-ip.yml reads it. The
gateway, `reserved` spans and `pools` the range must avoid are the network's effective
values (its entry over `networks.default`), which is what allocation uses.
"""

import ipaddress
import os
import re

import yaml

FACT_ADDRESS_KEYS = ("host", "prometheus_host", "ingress_vip", "ip", "ip_address")


def _network(text):
    try:
        return ipaddress.ip_network(str(text), strict=False)
    except ValueError:
        return None


def _address(text):
    try:
        return ipaddress.ip_address(str(text).strip())
    except ValueError:
        return None


def _span(text):
    """An address, "a-b" range or CIDR as an inclusive (first, last) pair, or None."""
    text = str(text).strip()
    if "-" in text:
        first, last = (_address(part) for part in text.split("-", 1))
        if first is None or last is None or first.version != last.version or first > last:
            return None
        return first, last
    if "/" in text:
        net = _network(text)
        return (net.network_address, net.broadcast_address) if net else None
    address = _address(text)
    return (address, address) if address else None


def _overlaps(a, b):
    return a[0] <= b[1] and b[0] <= a[1]


def _host_address(value):
    """The IPv4/IPv6 address a facts `host` value names, without scheme, port or path."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", value.strip())
    text = text.split("/", 1)[0]
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:
        text = text.split(":", 1)[0]
    return _address(text)


def fact_addresses(facts, path=""):
    """Yield (guest, address) for every guest address recorded in generated facts."""
    if isinstance(facts, dict):
        label = path
        if facts.get("instance") and str(facts["instance"]) not in path.split("."):
            label = "%s (%s)" % (path, facts["instance"]) if path else str(facts["instance"])
        for key, value in facts.items():
            child = "%s.%s" % (path, key) if path else str(key)
            if key in FACT_ADDRESS_KEYS:
                address = _host_address(value)
                if address is not None:
                    yield label or child, address
                    continue
            yield from fact_addresses(value, child)
    elif isinstance(facts, list):
        for index, value in enumerate(facts):
            yield from fact_addresses(value, "%s[%d]" % (path, index))


def _effective(networks, name):
    default = networks.get("default") if isinstance(networks.get("default"), dict) else {}
    effective = {k: v for k, v in default.items() if k != "dhcp"}
    effective.update(networks.get(name) or {})
    return effective


def validate_dhcp_ranges(networks, router_networks, facts, report):
    """Check each network's own dhcp.range against its cidr, fixed addresses and guests."""
    where = "proxmox.yml"
    guests = list(fact_addresses(facts)) if isinstance(facts, dict) else []
    for name, own in networks.items():
        if not isinstance(own, dict) or "dhcp" not in own:
            continue
        key = "networks.%s.dhcp" % name
        dhcp = own["dhcp"]
        if not isinstance(dhcp, dict) or not isinstance(dhcp.get("range"), str):
            report(where, key + ".range", 'required: the "a-b" span the router hands out')
            continue
        span = _span(dhcp["range"]) if "-" in dhcp["range"] else None
        if span is None or span[0].version != 4:
            report(where, key + ".range", '%r is not an IPv4 "a-b" range' % dhcp["range"])
            continue
        if name not in router_networks:
            report(where, key, "network %s declares a DHCP range but firewall.router.networks "
                   "does not list it, so no router serves it" % name)
        net = _effective(networks, name)
        cidr = _network(net.get("cidr"))
        if cidr is None:
            continue
        if span[0] not in cidr or span[1] not in cidr:
            report(where, key + ".range", "network %s: %s lies outside its cidr %s"
                   % (name, dhcp["range"], cidr))
            continue
        fixed = []
        if net.get("gateway"):
            fixed.append(("gateway", str(net["gateway"])))
        for entry in net.get("reserved") or []:
            fixed.append(("reserved", str(entry)))
        for pool, body in (net.get("pools") or {}).items():
            if isinstance(body, dict) and (body.get("range") or body.get("cidr")):
                fixed.append(("pool %s" % pool, str(body.get("range") or body.get("cidr"))))
        for label, text in fixed:
            other = _span(text)
            if other is not None and _overlaps(span, other):
                report(where, key + ".range", "network %s: the range includes %s %s"
                       % (name, label, text))
        for guest, address in guests:
            if address.version == 4 and span[0] <= address <= span[1]:
                report(where, key + ".range", "network %s: the range includes %s, the address "
                       "of guest %s in .generated/facts.yml" % (name, address, guest))


def _provider_hosts_router(provider_dir, provider):
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", provider):
        return False
    path = os.path.join(provider_dir, provider, "provider.yml")
    if not os.path.isfile(path):
        return False
    with open(path) as handle:
        meta = yaml.safe_load(handle)
    return isinstance(meta, dict) and meta.get("router") is True


def validate_router(infra, networks, report, provider_dir):
    """Check firewall.router against firewall.provider, firewall.interfaces and networks.

    ``provider_dir`` is ansible/tasks/providers/firewall; a provider may host the router
    only when its provider.yml declares ``router: true``.

    Returns the list of network names the router serves (empty when it declares none).
    """
    where = "infrastructure.yml"
    firewall = infra.get("firewall") if isinstance(infra.get("firewall"), dict) else {}
    router = firewall.get("router")
    if router is None:
        return []
    if not isinstance(router, dict):
        report(where, "firewall.router", "must be a mapping (instance, networks, wan, lan)")
        return []
    provider = firewall.get("provider", "none")
    if not _provider_hosts_router(provider_dir, provider):
        report(where, "firewall.router", "requires a firewall.provider whose provider.yml "
               "declares router: true (firewall.provider is %r)" % provider)
    instance = router.get("instance", "opnsense")
    if not isinstance(instance, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", instance):
        report(where, "firewall.router.instance", "must be an instance name such as opnsense")
    for side in ("wan", "lan"):
        value = (router.get(side) or {}).get("interface") if isinstance(router.get(side), dict) else None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.]+", value):
            report(where, "firewall.router.%s.interface" % side,
                   "required: the router's %s NIC name, e.g. igb0" % side.upper())
    served = router.get("networks")
    if not isinstance(served, list) or not served or not all(isinstance(n, str) for n in served):
        report(where, "firewall.router.networks", "a non-empty list of network names under "
               "networks: in proxmox.yml")
        return []
    interfaces = firewall.get("interfaces") if isinstance(firewall.get("interfaces"), list) else []
    untagged = []
    for name in served:
        key = "firewall.router.networks"
        if name not in networks:
            report(where, key, "%r is not a network declared in proxmox.yml" % name)
            continue
        net = _effective(networks, name)
        cidr = _network(net.get("cidr"))
        if cidr is None:
            report(where, key, "network %s has no subnet cidr the router can serve" % name)
            continue
        if not any(isinstance(entry, dict) and _network(entry.get("cidr")) == cidr
                   and entry.get("interface") for entry in interfaces):
            report(where, "firewall.interfaces", "network %s (%s) has no entry, so the router "
                   "has no interface name for it" % (name, cidr))
        if net.get("vlan") in (None, 0, "0"):
            untagged.append(name)
    if len(untagged) > 1:
        report(where, "firewall.router.networks", "networks %s are all untagged (vlan 0 or "
               "absent); the LAN parent carries one untagged network" % ", ".join(untagged))
    return [name for name in served if name in networks]
