#!/usr/bin/env python3
"""Guest firewall reconcile (ansible/files/proxmox/guest-firewall.py) and the PBS rule list.

Drives the real script against a stateful fake `pvesh` and `systemctl`: the disabled cluster
firewall, stopped pve-firewall, untagged guest and address mismatch refusals change nothing,
a first run writes the exact policy, and a second run reports no change. The PBS hook
(roles/pbs/tasks/network-filter-rules.yml) is rendered through ansible-playbook.

Guards against: the guest firewall reconcile changing an untagged guest, or not converging on a second run.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ansible/files/proxmox/guest-firewall.py"
BASE = "/nodes/pve-a/qemu/142"

FAKE_PVESH = '''#!/usr/bin/env python3
import json, sys
state_file, log_file = sys.argv[0] + ".state", sys.argv[0] + ".log"
state = json.load(open(state_file))
verb, path, *rest = sys.argv[1:]
opts = {rest[i][2:]: rest[i + 1] for i in range(0, len(rest) - 1, 2) if rest[i].startswith("--")}
if verb == "get":
    print(json.dumps(state.get(path)))
    sys.exit(0)
open(log_file, "a").write(verb + " " + path + "\\n")
if verb == "set" and path.endswith("/config"):
    state[path]["net0"] = opts["net0"]
elif verb == "set":
    state[path].update(opts)
elif verb == "create" and path.endswith("/ipset"):
    state[path].append({"name": opts["name"]}); state[path + "/" + opts["name"]] = []
elif verb == "create" and "/ipset/" in path:
    state[path].append({"cidr": opts["cidr"]})
elif verb == "create":
    state[path].insert(0, dict(opts))  # the real create API prepends
    for i, r in enumerate(state[path]): r["pos"] = i
elif verb == "delete" and "/rules/" in path:
    key, pos = path.rsplit("/", 1)
    state[key] = [r for r in state[key] if str(r["pos"]) != pos]
    for i, r in enumerate(state[key]): r["pos"] = i
elif verb == "delete":
    key, member = path.rsplit("/", 1)
    state[key] = [m for m in state[key] if m.get("cidr") != member]
json.dump(state, open(state_file, "w"))
'''


def fresh_state(**over):
    state = {
        "/cluster/firewall/options": {"enable": 1},
        BASE + "/config": {"tags": "_+lab;_pbs", "net0": "virtio=AA:BB:CC:00:00:01,bridge=vmbr0,tag=20",
                           "ipconfig0": "ip=192.0.2.20/24,gw=192.0.2.1"},
        BASE + "/firewall/ipset": [],
        BASE + "/firewall/rules": [],
        BASE + "/firewall/options": {},
    }
    state.update(over)
    return state


def spec():
    rules = [{"type": "in", "action": "ACCEPT", "proto": "tcp", "dport": "8007",
              "source": "192.0.2.5,192.0.2.6", "comment": "homelab-infra: pbs api"},
             {"type": "out", "action": "DROP", "dest": "10.0.0.0/8", "comment": "no private"}]
    return {"type": "qemu", "vmid": 142, "node": "pve-a", "address": "192.0.2.20", "rules": rules,
            "options": {"enable": 1, "ipfilter": 1, "macfilter": 1, "dhcp": 0, "ndp": 0,
                        "policy_in": "DROP", "policy_out": "DROP"}}


def run_script(state, firewall_running=True, request=None):
    with tempfile.TemporaryDirectory(prefix="guest-fw.") as tmp:
        bin_dir = Path(tmp)
        pvesh = bin_dir / "pvesh"
        pvesh.write_text(FAKE_PVESH)
        pvesh.chmod(0o755)
        Path(str(pvesh) + ".state").write_text(json.dumps(state))
        systemctl = bin_dir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit %d\n" % (0 if firewall_running else 3))
        systemctl.chmod(0o755)
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
        results = []
        for _ in range(2 if request is None else 1):
            done = subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(spec()),
                                  capture_output=True, text=True, env=env, check=False)
            results.append(done)
        log = Path(str(pvesh) + ".log")
        calls = log.read_text().splitlines() if log.exists() else []
        final = json.loads(Path(str(pvesh) + ".state").read_text())
        return results, calls, final


def refused(name, message, state, **kwargs):
    results, calls, _ = run_script(state, request=True, **kwargs)
    done = results[0]
    assert done.returncode == 2 and message in done.stderr, (name, done.stderr)
    assert not calls, (name, calls)


def test_script():
    refused("cluster off", "cluster firewall is disabled", fresh_state(**{"/cluster/firewall/options": {}}))
    refused("service down", "pve-firewall is not running", fresh_state(), firewall_running=False)
    state = fresh_state()
    state[BASE + "/config"]["tags"] = "_pbs"
    refused("untagged", "guest 142 is not tagged _+lab", state)
    state = fresh_state()
    state[BASE + "/config"]["ipconfig0"] = "ip=192.0.2.99/24"
    results, calls, _ = run_script(state, request=True)
    message = results[0].stderr
    assert results[0].returncode == 2 and "192.0.2.99" in message and "192.0.2.20" in message and not calls

    results, calls, final = run_script(fresh_state())
    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    first, second = (json.loads(r.stdout) for r in results)
    assert first["changed"] and not second["changed"], (first, second, results[1].stderr)
    assert "firewall=1" in final[BASE + "/config"]["net0"]
    assert [m["cidr"] for m in final[BASE + "/firewall/ipset/ipfilter-net0"]] == ["192.0.2.20"]
    assert [r["action"] for r in final[BASE + "/firewall/rules"]] == ["ACCEPT", "DROP"]
    assert [r["pos"] for r in final[BASE + "/firewall/rules"]] == [0, 1]
    assert final[BASE + "/firewall/options"]["policy_in"] == "DROP"
    n = len(calls)
    # Drift: a stray address and a stray rule are removed to reach exactly the policy.
    final[BASE + "/firewall/ipset/ipfilter-net0"].append({"cidr": "192.0.2.77"})
    final[BASE + "/firewall/rules"].append({"pos": 2, "type": "in", "action": "ACCEPT"})
    results, calls, final = run_script(final, request=True)
    assert json.loads(results[0].stdout)["changed"]
    assert [m["cidr"] for m in final[BASE + "/firewall/ipset/ipfilter-net0"]] == ["192.0.2.20"]
    assert len(final[BASE + "/firewall/rules"]) == 2
    # Drift: a rule switched off is switched back on.
    final[BASE + "/firewall/rules"][1]["enable"] = 0
    results, calls, final = run_script(final, request=True)
    assert json.loads(results[0].stdout)["changed"]
    assert [str(r.get("enable", 1)) for r in final[BASE + "/firewall/rules"]] == ["1", "1"]


PLAY = """- hosts: localhost
  gather_facts: false
  vars:
    instance: pbs
    app_config: {hosting: {method: %(method)s}, network_filter: {enabled: %(enabled)s, operator_addresses: [203.0.113.50]}}
    network_effective: {dns_servers: [192.0.2.53, 192.0.2.54]}
    pbs_filter_stack_tags: %(tags)s
    homelabinfra_config: {proxmox: {nodes: {pve-a: 192.0.2.11, pve-b: 192.0.2.12}}}
    homelabinfra_infra:
      notifications: %(notifications)s
      runner: {host: "http://192.0.2.30:4440"}
      reverse_proxy: {host: "http://192.0.2.40"}
  tasks:
    - ansible.builtin.add_host: {name: app-guest, ansible_host: 192.0.2.60, groups: lab_managed}
    - ansible.builtin.add_host: {name: "extra-{{ item }}", ansible_host: "192.0.2.{{ 100 + item }}", groups: lab_managed}
      loop: "{{ range(%(extra)s) | list | %(order)s }}"
    - ansible.builtin.add_host: {name: no-address, ansible_host: '', groups: lab_managed}
    - ansible.builtin.include_tasks: %(path)s
    - ansible.builtin.copy: {content: "{{ pbs_network_filter | to_json }}", dest: "%(out)s"}
"""


def render(method="native", enabled="true", tags="[]", extra=0, seed="0", notifications=None):
    ansible = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
    with tempfile.TemporaryDirectory(prefix="pbs-fw-render.") as tmp:
        out = Path(tmp) / "out.json"
        play = Path(tmp) / "play.yml"
        play.write_text(PLAY % {"method": method, "enabled": enabled, "tags": tags, "extra": extra, "order": "reverse" if seed == "2" else "list", "out": out,
                                "path": ROOT / "ansible/roles/pbs/tasks/network-filter-rules.yml", "notifications": json.dumps(notifications or {})})
        env = dict(os.environ, ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg"), PYTHONHASHSEED=seed)
        done = subprocess.run([ansible, "-i", "localhost,", "-c", "local", str(play)], capture_output=True, text=True, env=env,
                              cwd=tmp, check=False)
        assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-500:]
        return json.loads(out.read_text())


def test_rules():
    rules = render()["rules"]
    api, admin = rules[0], rules[1]
    assert api["dport"] == "8007" and set(api["source"].split(",")) == {
        "192.0.2.11", "192.0.2.12", "192.0.2.30", "192.0.2.40", "192.0.2.60"}, api
    assert admin["dport"] == "22,8007" and set(admin["source"].split(",")) == {
        "192.0.2.30", "203.0.113.50"}, admin
    out = [r for r in rules if r["type"] == "out"]
    assert [r["action"] for r in out][-1] == "ACCEPT" and out[-1]["dport"] == "80,443"
    drops = [i for i, r in enumerate(out) if r["action"] == "DROP"]
    accepts_before = [r for r in out[:drops[0]]]
    assert all(r["dest"] == "192.0.2.53,192.0.2.54" for r in accepts_before)
    assert {(r["proto"], r.get("dport", "")) for r in accepts_before} == {
        ("tcp", "53"), ("udp", "53"), ("udp", "123"), ("icmp", "")}
    assert "100.64.0.0/10" in out[drops[0]]["dest"] and "169.254.0.0/16" in out[drops[0]]["dest"]
    # Live regression: PBS webhook tests timed out because private-network DROP
    # preceded any exception for the notification destination.
    endpoints = {'provider': 'ntfy', 'host': 'http://127.0.0.1:8070',
                 'next': {'provider': 'gotify', 'host': 'https://127.0.0.2:8443'}}
    notified = render(notifications=endpoints)['rules']
    notification_rules = [r for r in notified if r['comment'].endswith('notifications')]
    assert {(r['dest'], r['dport']) for r in notification_rules} == {
        ('127.0.0.1', '8070'), ('127.0.0.2', '8443')}
    first_drop = next(i for i, r in enumerate(notified) if r['action'] == 'DROP')
    assert all(notified.index(r) < first_drop for r in notification_rules)
    assert all(r['type'] == 'out' and r['proto'] == 'tcp' for r in notification_rules)
    # The reconcile compares rules exactly, so the rendered order may not depend on hash order.
    assert render(extra=40, seed="1") == render(extra=40, seed="2") == render(extra=40, seed="3")
    many = [r for r in render(extra=40)["rules"] if r["comment"].endswith("api")]
    assert len(many) == 3 and all(len(r["source"]) <= 512 for r in many), many
    assert len(set(",".join(r["source"] for r in many).split(","))) == 45
    assert render(method="kubernetes") == {}
    assert render(enabled="false") == {}
    assert render(method="docker", tags='["_+lab", "_-docker", "_pbs"]')["rules"]
    assert render(method="docker", tags='["_+lab", "_-docker", "_pbs", "_vaultwarden"]') == {}


if __name__ == "__main__":
    test_script()
    test_rules()
    print("PASS guest firewall")
