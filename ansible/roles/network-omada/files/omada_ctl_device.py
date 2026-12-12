"""Management VLAN decoding shared by Omada switch and AP controller records."""


def management_vlan(record, networks, switch=False):
    setting = record.get("mvlanSetting") or {}
    if setting:
        enabled = setting.get("mode") == 1
    elif "mvlanEnable" in record:
        enabled = bool(record["mvlanEnable"])
    else:
        enabled = switch and bool(record.get("mvlanNetworkId") or record.get("mvlanBridgeVlan"))
    if not enabled:
        return 1 if switch else None
    net_id = setting.get("lanNetworkId") if setting else record.get("mvlanNetworkId")
    for network in networks:
        if network.get("id") == net_id:
            return int(network.get("vlan") or 1)
    bridge = setting.get("bridgeVlan") if setting else record.get("mvlanBridgeVlan")
    if bridge:
        return int(bridge)
    raise ValueError("the device's management VLAN network is absent from the controller's networks")
