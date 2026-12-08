#!/usr/bin/env python3
"""Check node networking's plan against recorded Proxmox node network data.

Checks: each VLAN-aware bridge's VLAN list comes from networks: (after networks.default
inheritance); the plan creates or updates only declared bridges with the pvesh commands it
reports; every refusal (own VLAN list, management bridge ports, shared or addressed ports,
armed timer, pending changes) stops the plan with no commands; a rerun on the applied data
plans nothing; a management address on a VLAN interface protects its parent bridge;
drift outside the four managed settings is reported; and the playbook
changes nothing while disabled and refuses bad inputs before reading a node.

Guards against: a node networking run that touches an undeclared interface, moves the
management address, or keeps changing a node that already matches.
"""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile

import sys; from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

PLANNER = ROOT / "ansible/scripts/proxmox-node-network-plan.py"
PLAYBOOK = ROOT / "ansible/playbooks/network/node-network.yml"
PYTHON = Path.home() / ".venvs/homelab-ansible/bin/python"
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
failures = []

# `pvesh get /nodes/<node>/network --output-format json` as Proxmox VE 9 returns it.
RECORDED = [
    {"iface": "eno1", "type": "eth", "method": "manual", "families": ["inet"],
     "active": 1, "exists": 1, "priority": 3},
    {"iface": "eno2", "type": "eth", "method": "manual", "families": ["inet"],
     "active": 1, "exists": 1, "priority": 4},
    {"iface": "eno3", "type": "eth", "method": "manual", "families": ["inet"],
     "active": 1, "exists": 1, "priority": 5},
    {"iface": "eno4", "type": "eth", "method": "static", "families": ["inet"],
     "address": "198.51.100.5", "netmask": "24", "cidr": "198.51.100.5/24",
     "active": 1, "exists": 1, "priority": 6},
    {"iface": "vmbr0", "type": "bridge", "method": "static", "families": ["inet"],
     "address": "192.0.2.11", "netmask": "24", "cidr": "192.0.2.11/24",
     "gateway": "192.0.2.1", "bridge_ports": "eno1", "bridge_stp": "off", "bridge_fd": "0",
     "bridge_vlan_aware": 1, "bridge_vids": "2-4094", "autostart": 1, "active": 1,
     "priority": 7},
    {"iface": "vmbr9", "type": "bridge", "method": "manual", "families": ["inet"],
     "bridge_ports": "eno3", "bridge_stp": "off", "bridge_fd": "0", "autostart": 1,
     "active": 1, "priority": 8},
]
NETWORKS = {
    "default": {"cidr": "192.0.2.0/24", "bridge": "vmbr0", "vlan": 0},
    "shared": {"cidr": "192.0.2.64/26", "vlan": 20},            # inherits vmbr0
    "media": {"cidr": "203.0.113.0/26", "vlan": "40"},          # inherits vmbr0
    "estate": {"cidr": "203.0.113.64/26", "bridge": "vmbr1", "vlan": 30},
    "storage": {"cidr": "203.0.113.128/26", "bridge": "vmbr1", "vlan": 30},
    "flat": {"cidr": "203.0.113.192/26", "bridge": "vmbr1"},    # inherits vlan 0
}
ENTRY = {"bridges": {
    "vmbr0": {"ports": ["eno1"], "vlan_aware": True, "mtu": 1500},
    "vmbr1": {"ports": ["eno2"], "vlan_aware": True, "mtu": 9000},
}}


def check(label, condition, detail=""):
    if condition:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL {label}" + (f"\n{detail}" if detail else ""))


def run_plan(entry=ENTRY, interfaces=RECORDED, networks=NETWORKS, **extra):
    payload = {"node": "node-a", "node_address": "192.0.2.11", "entry": entry,
               "networks": networks, "interfaces": interfaces, **extra}
    result = subprocess.run([str(PYTHON), str(PLANNER)], input=json.dumps(payload),
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return {"error": result.stderr.strip()}
    return json.loads(result.stdout)


def applied(interfaces):
    """The recorded data as Proxmox reports it after the first plan is applied."""
    data = copy.deepcopy(interfaces)
    by_name = {i["iface"]: i for i in data}
    by_name["vmbr0"]["bridge_vids"] = "20 40"
    data.append({"iface": "vmbr1", "type": "bridge", "method": "manual",
                 "families": ["inet"], "bridge_ports": "eno2", "bridge_stp": "off",
                 "bridge_fd": "0", "bridge_vlan_aware": 1, "bridge_vids": "30",
                 "mtu": "9000", "autostart": 1, "active": 1, "priority": 9})
    return data


def test_vlan_list():
    planner = {}
    exec(compile(PLANNER.read_text(), str(PLANNER), "exec"), planner)
    check("VLANs on vmbr0 come from networks inheriting it from default (0 excluded)",
          planner["bridge_vlans"](NETWORKS, "vmbr0") == [20, 40],
          planner["bridge_vlans"](NETWORKS, "vmbr0"))
    check("VLANs on vmbr1 are deduplicated and an untagged network adds none",
          planner["bridge_vlans"](NETWORKS, "vmbr1") == [30])
    inherited = {"default": {"bridge": "vmbr0", "vlan": 10}, "other": {"cidr": "x"}}
    check("a network without its own vlan inherits default's",
          planner["bridge_vlans"](inherited, "vmbr0") == [10])
    check("a live range list parses to its VLAN IDs",
          planner["parse_vids"]("10,20-22 30") == {10, 20, 21, 22, 30})
    check("an absent live list is Proxmox's default 2-4094",
          planner["parse_vids"](None) == set(range(2, 4095)))


def test_plan():
    plan = run_plan()
    check("the recorded node plans a change", plan.get("changed") is True, plan)
    check("the management interface is the bridge carrying the node address",
          plan.get("management_iface") == "vmbr0", plan)
    check("the plan reports each difference", plan.get("differences") == [
        "node-a/vmbr0: VLANs 2-4094 -> 20 40",
        "node-a/vmbr1: absent -> create (ports eno2, VLAN-aware on, VLANs 30, MTU 9000)",
    ], plan.get("differences"))
    check("the plan updates vmbr0's VLAN list, creates vmbr1, then reloads", plan.get("commands") == [
        ["pvesh", "set", "/nodes/node-a/network/vmbr0", "--type", "bridge",
         "--bridge_vids", "20 40"],
        ["pvesh", "create", "/nodes/node-a/network", "--iface", "vmbr1", "--type", "bridge",
         "--autostart", "1", "--bridge_ports", "eno2", "--bridge_vlan_aware", "1",
         "--bridge_vids", "30", "--mtu", "9000"],
        ["pvesh", "set", "/nodes/node-a/network"],
    ], plan.get("commands"))
    flat = " ".join(" ".join(c) for c in plan.get("commands", []))
    check("no command removes an interface or writes an address or gateway",
          not any(word in flat for word in ("delete /nodes", "--cidr", "--address", "--gateway",
                                             "vmbr9", "eno4")), flat)

    rerun = run_plan(interfaces=applied(RECORDED), baseline=RECORDED)
    check("a rerun on the applied node plans nothing",
          rerun.get("changed") is False and rerun.get("commands") == []
          and rerun.get("differences") == [] and rerun.get("refusals") == [], rerun)
    check("the applied node shows no drift from its baseline", rerun.get("drift") == [], rerun)

    off = copy.deepcopy(applied(RECORDED))
    by_name = {i["iface"]: i for i in off}
    by_name["vmbr1"].update({"bridge_vlan_aware": 0, "mtu": "1500"})
    by_name["vmbr1"].pop("bridge_vids")
    plan = run_plan(interfaces=off)
    check("turning VLAN-aware back on and the MTU are planned as one update", plan.get("commands", [None])[0] == [
        "pvesh", "set", "/nodes/node-a/network/vmbr1", "--type", "bridge",
        "--bridge_vlan_aware", "1", "--bridge_vids", "30", "--mtu", "9000"], plan)

    plain = {"bridges": {"vmbr1": {"ports": [], "vlan_aware": False}}}
    plan = run_plan(entry=plain, interfaces=applied(RECORDED))
    check("emptying ports and switching VLAN-aware off delete those settings", plan.get("commands", [None])[0] == [
        "pvesh", "set", "/nodes/node-a/network/vmbr1", "--type", "bridge", "--mtu", "1500",
        "--delete", "bridge_ports,bridge_vlan_aware"], plan)

    moved = applied(RECORDED)
    {i["iface"]: i for i in moved}["vmbr0"].update({"gateway": "192.0.2.254"})
    moved = [i for i in moved if i["iface"] != "vmbr9"]
    drift = run_plan(interfaces=moved, baseline=RECORDED).get("drift")
    check("drift names a changed gateway and a removed undeclared bridge",
          drift == ["vmbr0: gateway changed", "vmbr9: removed"], drift)


def refused(label, expect, **kwargs):
    plan = run_plan(**kwargs)
    refusals = plan.get("refusals", [])
    check(f"refuses {label}", any(expect in r for r in refusals), plan)
    check(f"refusing {label} plans no command",
          plan.get("commands") == [] and plan.get("changed") is False, plan)


def entry_with(bridge, **spec):
    return {"bridges": {**ENTRY["bridges"], bridge: spec}}


def test_refusals():
    refused("a bridge entry with its own VLAN list",
            "proxmox.node_network.nodes.node-a.bridges.vmbr1 declares its own VLAN list (vlans)",
            entry=entry_with("vmbr1", ports=["eno2"], vlan_aware=True, vlans=[30]))
    refused("a change to the management bridge's ports",
            "node-a/vmbr0 carries the node's management address; changing its ports",
            entry=entry_with("vmbr0", ports=["eno1", "eno2"], vlan_aware=True))
    refused("a port taken from the management bridge",
            "port eno1 is also a member of vmbr0 (the management bridge)",
            entry={"bridges": {"vmbr1": {"ports": ["eno1"], "vlan_aware": False}}})
    refused("a port taken from an undeclared bridge", "port eno3 is also a member of vmbr9",
            entry=entry_with("vmbr1", ports=["eno3"], vlan_aware=False))
    refused("a port that carries an address", "port eno4 carries an address",
            entry=entry_with("vmbr1", ports=["eno4"], vlan_aware=False))
    refused("a port the node does not have", "port eno9 does not exist on the node",
            entry=entry_with("vmbr1", ports=["eno9"], vlan_aware=False))
    refused("a VLAN-aware bridge that no network tags",
            "bridges.vmbr2 is VLAN-aware, but no network under networks: carries a VLAN on vmbr2",
            entry=entry_with("vmbr2", ports=[], vlan_aware=True))
    refused("a timer still armed from an earlier run",
            "homelab-infra-net-rollback.timer from an earlier run is still armed",
            rollback_armed=True)
    refused("pending changes in interfaces.new", "pending network changes", pending_changes=True)
    refused("a node whose management address no interface carries",
            "no interface carries the management address",
            interfaces=[i for i in RECORDED if i["iface"] != "vmbr0"],
            entry={"bridges": {"vmbr1": {"ports": ["eno2"], "vlan_aware": False}}})
    refused("an MTU out of range", "bridges.vmbr1.mtu must be a number",
            entry=entry_with("vmbr1", ports=["eno2"], mtu=100))


def vlan_management(recorded=RECORDED):
    """The recorded node with its management address on vmbr0.10 instead of vmbr0."""
    data = copy.deepcopy(recorded)
    vmbr0 = {i["iface"]: i for i in data}["vmbr0"]
    for key in ("address", "netmask", "cidr", "gateway"):
        vmbr0.pop(key)
    vmbr0["method"] = "manual"
    data.append({"iface": "vmbr0.10", "type": "vlan", "method": "static",
                 "families": ["inet"], "address": "192.0.2.11", "netmask": "24",
                 "cidr": "192.0.2.11/24", "gateway": "192.0.2.1", "autostart": 1,
                 "active": 1, "priority": 9})
    return data


def test_vlan_management():
    tagged = {**NETWORKS, "mgmt": {"cidr": "192.0.2.0/24", "bridge": "vmbr0", "vlan": 10}}
    vlan_data = vlan_management()
    for label, ports in (("empty", []), ("replace", ["eno2"])):
        refused(f"a change that would {label} the ports of the parent of a management VLAN",
                "node-a/vmbr0 carries the node's management address through vmbr0.10; "
                "changing its ports",
                interfaces=vlan_data, networks=tagged,
                entry={"bridges": {"vmbr0": {"ports": ports, "vlan_aware": True}}})
    refused("a port taken from the parent of a management VLAN",
            "port eno1 is also a member of vmbr0 (the management bridge)",
            interfaces=vlan_data,
            entry={"bridges": {"vmbr1": {"ports": ["eno1"], "vlan_aware": False}}})
    refused("a VLAN list that drops the management VLAN from its parent bridge",
            "its VLAN list would drop management VLAN 10",
            interfaces=vlan_data,
            entry={"bridges": {"vmbr0": {"ports": ["eno1"], "vlan_aware": True}}})
    plan = run_plan(interfaces=vlan_data, networks=tagged,
                    entry={"bridges": {"vmbr0": {"ports": ["eno1"], "vlan_aware": True}}})
    check("a management VLAN protects its parent bridge too",
          plan.get("management_path") == ["vmbr0.10", "vmbr0"], plan)
    check("the parent bridge's VLAN list may still change when it keeps the management VLAN",
          plan.get("refusals") == [] and plan.get("commands", [None])[0] == [
              "pvesh", "set", "/nodes/node-a/network/vmbr0", "--type", "bridge",
              "--bridge_vids", "10 20 40"], plan)

    on_port = copy.deepcopy(RECORDED)
    on_port = [i for i in on_port if i["iface"] != "vmbr0"] + [
        {"iface": "eno1.10", "type": "vlan", "method": "static", "families": ["inet"],
         "address": "192.0.2.11", "cidr": "192.0.2.11/24", "autostart": 1, "active": 1}]
    refused("a port whose VLAN carries the management address",
            "port eno1 carries the node's management address",
            interfaces=on_port,
            entry={"bridges": {"vmbr1": {"ports": ["eno1"], "vlan_aware": False}}})
    unresolved = [i for i in vlan_management() if i["iface"] != "vmbr0.10"] + [
        {"iface": "vlan10", "type": "vlan", "method": "static", "families": ["inet"],
         "address": "192.0.2.11", "cidr": "192.0.2.11/24", "autostart": 1, "active": 1}]
    refused("a management VLAN whose parent cannot be resolved",
            "depends on vlan10, whose parent interface or VLAN cannot be resolved",
            interfaces=unresolved)


def run_playbook(config, **options):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "vars.json"
        cfg.write_text(json.dumps({"homelabinfra_config": config, **options}))
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg"),
                   ANSIBLE_NOCOLOR="1", HOMELABINFRA_VAULT_FILE="")
        result = subprocess.run(
            [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(PLAYBOOK), "-e", f"@{cfg}"],
            capture_output=True, text=True, env=env, cwd=str(ROOT / "ansible"))
    return result, " ".join((result.stdout + result.stderr).split())


def test_playbook():
    base = {"proxmox": {"node": "node-a", "api_host": "192.0.2.11"}}
    result, text = run_playbook(base)
    check("absent enabled: the playbook succeeds", result.returncode == 0, text[-2000:])
    check("absent enabled: it reports that no node was read or changed",
          "proxmox.node_network.enabled is not true; no node was read or changed" in text)
    check("absent enabled: no node is read", "Read the node" not in text, text[-2000:])

    enabled = {"proxmox": {**base["proxmox"], "node_network": {
        "enabled": True, "nodes": {"node-a": ENTRY}}}}
    cases = [
        ("a node that has no entry", {"node": "node-b"}, enabled,
         "node must be `all` or one of the nodes under proxmox.node_network.nodes"),
        ("a rollback drill on every node", {"withhold_confirmation": "true"}, enabled,
         "name one node for a rollback drill"),
        ("a rollback time under 60 seconds", {"node": "node-a"},
         {"proxmox": {**enabled["proxmox"], "node_network": {
             **enabled["proxmox"]["node_network"], "rollback_seconds": 30}}},
         "rollback_seconds must be a whole number of seconds, at least 60"),
        ("a mode other than check or apply", {"mode": "force"}, enabled,
         "mode must be check or apply"),
    ]
    for label, options, config, message in cases:
        result, text = run_playbook(config, **options)
        check(f"refuses {label} before reading a node",
              result.returncode != 0 and message in text and "Read the node" not in text,
              text[-2000:])


def test_apply_block_condition():
    # Every task in a block re-evaluates the block's `when`, and the verification read
    # replaces _nn_plan; a block condition on _nn_plan skipped the verify and cancel tasks.
    import yaml
    tasks = yaml.safe_load((ROOT / "ansible/tasks/proxmox/node-network-apply.yml").read_text())
    blocks = [t for t in tasks if "block" in t]
    check("the apply block exists", len(blocks) == 1)
    condition = str(blocks[0].get("when", "")) if blocks else ""
    check("the apply block's condition does not read _nn_plan, which verification replaces",
          condition != "" and "_nn_plan" not in condition, condition)


def main():
    for tool in (PYTHON, ANSIBLE):
        if not tool.exists():
            print(f"node network test: {tool} is missing", file=sys.stderr)
            return 1
    test_vlan_list()
    test_plan()
    test_refusals()
    test_vlan_management()
    test_playbook()
    test_apply_block_condition()
    if failures:
        print(f"node network test: {len(failures)} failure(s)")
        return 1
    print("node network test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
