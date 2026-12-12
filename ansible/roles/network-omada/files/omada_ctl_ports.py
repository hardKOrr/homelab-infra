#!/usr/bin/env python3
"""Controller switch port writes preserve settings outside the device entry."""

WRITABLE = set("""
name tagIds voiceNetworkEnable
voiceNetworkId voiceBridgeVlan voiceDscpEnable voiceDscp portAlertEnable
disable profileId profileOverrideEnable
profileVlanOverrideEnable linkSpeed duplex igmpSnoopingEnable bandWidthCtrlType
bandCtrl stormCtrl spanningTreeEnable spanningTreeSetting loopbackDetectEnable
loopbackDetectVlanBasedEnable igmpFastLeaveEnable mldFastLeaveEnable dhcpSnoopEnable arpDetectEnable
impbs portIsolationEnable eeeEnable flowControlEnable fastLeaveEnable
dhcpL2RelaySettings dot1pPriority trustMode qosQueueEnable queueId
removedOuiBasedRuleIds operation mirroredPorts mirroredLags lagSetting
lagDelete dot1x poe lldpMedEnable topoNotifyEnable
""".split())


def vlan_payload(raw, desired, have, ids):
    native = desired["pvid"] if desired["pvid"] is not None else have["pvid"]
    members = desired["member"] if desired["owns_member"] else have["member"]
    return dict(nativeNetworkId=ids[native], networkTagsSetting=2,
                tagNetworkIds=[ids[v] for v, kind in sorted(members.items())
                               if kind == "tagged" and v != native],
                untagNetworkIds=[ids[v] for v, kind in sorted(members.items())
                                 if kind == "untagged" and v != native])


def profile_id(run, raw, vlan):
    """6.3's port PATCH follows its profile for VLANs, ignoring VLAN overrides.

    Keep a profile per owned port; never change a profile shared with another port.
    Port configuration outside VLAN membership stays in the port's override.
    """
    path = f"/sites/{run.site}/setting/lan/profiles"
    source = run.api.call("GET", path + "/" + raw["profileId"])
    name = f"homelab-infra-{run.name}-port{raw['port']}"
    owned = next((p for p in run.api.rows(path) if p.get("name") == name), None)
    if not owned:
        body = {k: v for k, v in source.items()
                if k not in ("id", "site", "flag", "prohibitModify", "resource")}
        body.update(vlan, name=name, vlanConfigEnable=True)
        owned = run.api.call("POST", path, body)
    else:
        current = run.api.call("GET", path + "/" + owned["id"])
        if any(current.get(k) != v for k, v in vlan.items()):
            run.api.call("PATCH", path + "/" + owned["id"], dict(current, **vlan))
    return owned["id"]


def payload(raw, desired, have, ids, profile):
    result = {k: v for k, v in raw.items() if k in WRITABLE}
    result.update(profileId=profile, profileVlanOverrideEnable=False)
    if desired["poe"] is not None:
        result.update(poe=int(desired["poe"]), profileOverrideEnable=True)
    return result
