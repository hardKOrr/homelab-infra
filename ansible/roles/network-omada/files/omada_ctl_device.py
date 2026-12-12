"""Management VLAN decoding shared by Omada switch and AP controller records."""


def default_network(networks):
    """The controller's built-in Default network: what a device uses with no management VLAN."""
    return next((n for n in networks if n.get("name") == "Default"), None)


def management_vlan(record, networks, switch=False):
    setting = record.get("mvlanSetting") or {}
    if setting:
        enabled = setting.get("mode") == 1
    elif "mvlanEnable" in record:
        enabled = bool(record["mvlanEnable"])
    else:
        enabled = switch and bool(record.get("mvlanNetworkId") or record.get("mvlanBridgeVlan"))
    if not enabled:
        if not switch:
            return None
        default = default_network(networks)
        return int(default.get("vlan") or 1) if default else 1
    net_id = setting.get("lanNetworkId") if setting else record.get("mvlanNetworkId")
    for network in networks:
        if network.get("id") == net_id:
            return int(network.get("vlan") or 1)
    bridge = setting.get("bridgeVlan") if setting else record.get("mvlanBridgeVlan")
    if bridge:
        return int(bridge)
    raise ValueError("the device's management VLAN network is absent from the controller's networks")
