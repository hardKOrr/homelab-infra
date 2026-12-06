#!/usr/bin/env python3
"""Reconcile one Proxmox guest's firewall to an exact policy, through `pvesh` on its node.

Run on the guest's node by tasks/proxmox/reconcile-guest-firewall.yml. JSON on stdin:
  type      qemu | lxc
  vmid      the guest
  node      the guest's node
  address   the address Deploy assigned to net0; the only member of the `ipfilter-net0` set
  options   {option: value} the guest firewall must have (enable, ipfilter, macfilter, ...)
  rules     ordered list of {type, action, proto, dport, source, dest, comment}
  tag       the ownership tag the guest must carry (default `_+lab`)

Every refusal happens before any change: cluster firewall disabled, `pve-firewall` not
running, guest not tagged, net0's address different from `address`. Then the script sets
firewall=1 on net0, the options, the IP set and the rules so the guest has exactly the policy,
and prints {"changed": bool, "changes": [...]}. A refusal prints the reason on stderr, exit 2.
"""

import json
import re
import subprocess
import sys

IPSET = "ipfilter-net0"
RULE_FIELDS = ("type", "action", "proto", "dport", "source", "dest", "comment")


class Refusal(Exception):
    pass


def pvesh(*args, check=True):
    done = subprocess.run(["pvesh", *args], capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        raise Refusal(f"pvesh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done


def pvesh_json(path):
    return json.loads(pvesh("get", path, "--output-format", "json").stdout or "null")


def bare(address):
    return re.sub(r"/(32|128)$", "", str(address).strip())


def net0_address(config, guest_type):
    if guest_type == "qemu":
        line = str(config.get("ipconfig0", ""))
    else:
        line = str(config.get("net0", ""))
    match = re.search(r"(?:^|,)ip=([^,]+)", line)
    return re.sub(r"/\d+$", "", match.group(1)) if match else ""


def normalize_rule(rule):
    out = {}
    for field in RULE_FIELDS:
        value = rule.get(field, "")
        value = "" if value is None else str(value)
        out[field] = value.lower() if field in ("type", "proto") else (
            value.upper() if field == "action" else value)
    # An absent `enable` means enabled; a rule switched off is drift.
    enable = rule.get("enable", 1)
    out["enable"] = "0" if str(enable) in ("0", "False", "false") else "1"
    return out


def preflight(spec):
    base = f"/nodes/{spec['node']}/{spec['type']}/{spec['vmid']}"
    cluster = pvesh_json("/cluster/firewall/options") or {}
    if int(cluster.get("enable", 0) or 0) != 1:
        raise Refusal("the Proxmox cluster firewall is disabled; refusing to filter guest "
                      f"{spec['vmid']} (no firewall change made)")
    running = subprocess.run(["systemctl", "is-active", "--quiet", "pve-firewall"], check=False)
    if running.returncode != 0:
        raise Refusal(f"pve-firewall is not running on node {spec['node']}; refusing to filter "
                      f"guest {spec['vmid']} (no firewall change made)")
    config = pvesh_json(f"{base}/config") or {}
    tags = re.split(r"[;,]", str(config.get("tags", "")))
    if spec.get("tag", "_+lab") not in [t.strip() for t in tags]:
        raise Refusal(f"guest {spec['vmid']} is not tagged {spec.get('tag', '_+lab')}; its "
                      "firewall was left unchanged")
    actual = net0_address(config, spec["type"])
    if actual != bare(spec["address"]):
        raise Refusal(f"guest {spec['vmid']} net0 address is '{actual}' but Deploy would put "
                      f"'{bare(spec['address'])}' in {IPSET}; no firewall change made")
    return base, config


def reconcile(spec):
    base, config = preflight(spec)
    changes = []

    net0 = str(config.get("net0", ""))
    if not re.search(r"(?:^|,)firewall=1(?:,|$)", net0):
        stripped = re.sub(r",?firewall=[01]", "", net0)
        pvesh("set", f"{base}/config", "--net0", f"{stripped},firewall=1")
        changes.append("net0 firewall=1")

    # The IP set and the rules exist before the options turn filtering on, so a guest is
    # never filtered by a half-written policy.
    sets = {s.get("name") for s in (pvesh_json(f"{base}/firewall/ipset") or [])}
    if IPSET not in sets:
        pvesh("create", f"{base}/firewall/ipset", "--name", IPSET)
        changes.append(f"ipset {IPSET}")
    members = [m.get("cidr") for m in (pvesh_json(f"{base}/firewall/ipset/{IPSET}") or [])]
    wanted = bare(spec["address"])
    for member in members:
        if bare(member) != wanted:
            pvesh("delete", f"{base}/firewall/ipset/{IPSET}/{member}")
            changes.append(f"ipset remove {member}")
    if wanted not in [bare(m) for m in members]:
        pvesh("create", f"{base}/firewall/ipset/{IPSET}", "--cidr", wanted)
        changes.append(f"ipset add {wanted}")

    live = pvesh_json(f"{base}/firewall/rules") or []
    desired = [normalize_rule(r) for r in spec["rules"]]
    if [normalize_rule(r) for r in live] != desired:
        for rule in sorted(live, key=lambda r: int(r["pos"]), reverse=True):
            pvesh("delete", f"{base}/firewall/rules/{rule['pos']}")
        # The create API prepends each rule, so the last rule is created first.
        for rule in reversed(desired):
            args = ["create", f"{base}/firewall/rules", "--enable", "1"]
            for field in RULE_FIELDS:
                if rule[field]:
                    args += [f"--{field}", rule[field]]
            pvesh(*args)
        changes.append("rules")

    current = pvesh_json(f"{base}/firewall/options") or {}
    differing = {k: v for k, v in spec["options"].items() if str(current.get(k, "")) != str(v)}
    if differing:
        args = ["set", f"{base}/firewall/options"]
        for key, value in differing.items():
            args += [f"--{key}", str(value)]
        pvesh(*args)
        changes.append("options " + ",".join(sorted(differing)))
    return {"changed": bool(changes), "changes": changes}


def main():
    spec = json.load(sys.stdin)
    try:
        print(json.dumps(reconcile(spec)))
    except Refusal as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
