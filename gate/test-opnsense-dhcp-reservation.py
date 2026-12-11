#!/usr/bin/env python3
"""A device's DHCP reservation on the lab's router (tasks/firewall/opnsense-dhcp-reservation.yml).

Checks, against gate/fake_kea.py: a new reservation (and the pool-less subnet and interface
it needs) is written and Kea reloaded; a second run changes nothing; a failed reload leaves a saved reservation that the next apply activates; check mode reports the
reservation it would add and writes nothing; a reservation of its own that holds the MAC at
another address is replaced; a foreign reservation on the MAC or on the address, in any mode,
is refused and left in place; an existing subnet is used unchanged; Kea disabled is refused and
never enabled.

Guards against: a task that deletes or edits DHCP records homelab-infra did not create, turns
Kea on for the whole router, or writes during a check.
"""

import copy
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_kea import serve  # noqa: E402

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
failures = []
MAC = "34:60:f9:00:00:01"
ADDRESS = "192.0.2.15"
CIDR = "192.0.2.0/24"


def check(name, ok, detail=""):
    if not ok:
        failures.append(f"{name}: {detail}")


def fresh(**over):
    state = {"enabled": True, "interfaces": {"lan": False, "opt4": True}, "subnets": [],
             "reservations": [], "serial": 1}
    state.update(over)
    return state


def run(server, root, check_mode=False):
    server.calls.clear()
    server.writes.clear()
    play = [{
        "hosts": "localhost", "gather_facts": False,
        "vars": {
            "homelabinfra_config": {
                "networks": {"default": {"gateway": "192.0.2.1"},
                             "management": {"cidr": CIDR, "gateway": "192.0.2.1"}},
                "infrastructure": {"firewall": {"interfaces": [{"cidr": CIDR, "interface": "lan"}]}}},
            "homelabinfra_infra": {"firewall": {"host": f"http://127.0.0.1:{server.server_port}",
                                                "validate_certs": False}},
            "homelabinfra_vault": {"firewall-admin": {"api_key": "fixture-admin-key",
                                                      "api_secret": "fixture-admin-secret"}},
            "dhcp_reservation_address": ADDRESS, "dhcp_reservation_mac": MAC.upper().replace(":", "-"),
            "dhcp_reservation_name": "ap-wall", "dhcp_reservation_check": check_mode},
        "tasks": [
            {"ansible.builtin.include_tasks": str(repo / "ansible/tasks/firewall/opnsense-dhcp-reservation.yml")},
            {"ansible.builtin.debug": {"msg": "changes={{ dhcp_reservation_changes | join('|') }} "
                                              "changed={{ dhcp_reservation_changed }}"}}]}]
    path = root / "play.yml"
    path.write_text(yaml.safe_dump(play))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                            capture_output=True, text=True, check=False,
                            env={**os.environ, "ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg")})
    output = result.stdout + result.stderr
    check("secrets stay out of the output", "fixture-admin-secret" not in output)
    return result, output


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)

    def case(state):
        server = serve(state)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def mine(row):
        return row["description"] == "homelab-infra ap-wall"

    # A new reservation: subnet, interface and reservation are written, Kea reloads.
    server = case(fresh())
    result, out = run(server, root)
    state = server.state
    check("new: run succeeds", result.returncode == 0, out[-1500:])
    check("new: pool-less subnet", [s["subnet"] for s in state["subnets"]] == [CIDR]
          and state["subnets"][0]["pools"] == "", state["subnets"])
    check("new: interface added, others kept", state["interfaces"] == {"lan": True, "opt4": True},
          state["interfaces"])
    check("new: one reservation of its own", len(state["reservations"]) == 1
          and state["reservations"][0]["hw_address"] == MAC and mine(state["reservations"][0]),
          state["reservations"])
    check("new: reloaded and active", "POST service/reconfigure" in server.calls
          and [r["ip_address"] for r in state["active"]] == [ADDRESS], server.calls)

    # A second run changes nothing and writes nothing.
    result, out = run(server, root)
    check("again: succeeds with no write", result.returncode == 0 and not server.writes and "changed=False" in out,
          f"{server.writes} {out[-800:]}")

    # The reload fails after the records were saved: the run fails, and the next apply, which
    # sees nothing to write, activates the saved reservation.
    server6 = case(fresh(reconfigure_failures=1))
    result, out = run(server6, root)
    check("reload failure: run fails, record saved but not active", result.returncode != 0
          and len(server6.state["reservations"]) == 1 and not server6.state.get("active"), out[-800:])
    result, out = run(server6, root)
    check("reload failure, next apply: activated with nothing to write", result.returncode == 0
          and not server6.writes and [r["ip_address"] for r in server6.state["active"]] == [ADDRESS],
          f"{server6.writes} {server6.state.get('active')} {out[-800:]}")

    # Check mode on a router that lacks the reservation: reports it, writes nothing.
    server2 = case(fresh(subnets=[{"uuid": "s1", "subnet": CIDR, "pools": "", "description": "foreign"}],
                         interfaces={"lan": True}))
    result, out = run(server2, root, check_mode=True)
    check("check: succeeds, reports the reservation", result.returncode == 0 and f"reserve {ADDRESS}" in out,
          out[-1200:])
    check("check: writes nothing, no reload", not server2.writes and not server2.state["reservations"]
          and "POST service/reconfigure" not in server2.calls, server2.calls)

    # An existing subnet is used as it is.
    result, out = run(server2, root)
    check("existing subnet: reservation added to it, subnet unchanged",
          result.returncode == 0 and len(server2.state["subnets"]) == 1
          and server2.state["subnets"][0]["description"] == "foreign"
          and server2.state["reservations"][0]["subnet"] == "s1"
          and "POST dhcpv4/add_subnet" not in server2.writes, f"{server2.writes} {server2.state}")

    # A stale reservation of its own (the MAC at another address) is replaced.
    stale = {"uuid": "old", "subnet": "s1", "ip_address": "192.0.2.99", "hw_address": MAC,
             "description": "homelab-infra ap-wall"}
    server3 = case(fresh(subnets=[{"uuid": "s1", "subnet": CIDR}], interfaces={"lan": True},
                         reservations=[stale]))
    result, out = run(server3, root)
    check("stale own: replaced", result.returncode == 0 and [r["ip_address"] for r in server3.state["reservations"]]
          == [ADDRESS], f"{server3.state['reservations']} {out[-800:]}")

    # A foreign reservation on the MAC or on the address is refused and left in place.
    for label, row in (("mac", {"uuid": "f1", "subnet": "s1", "ip_address": "192.0.2.77",
                                "hw_address": MAC, "description": "printer"}),
                       ("address", {"uuid": "f2", "subnet": "s1", "ip_address": ADDRESS,
                                    "hw_address": "aa:bb:cc:00:00:09", "description": ""})):
        for check_mode in (False, True):
            keep = copy.deepcopy(row)
            server4 = case(fresh(subnets=[{"uuid": "s1", "subnet": CIDR}], interfaces={"lan": True},
                                 reservations=[keep]))
            result, out = run(server4, root, check_mode=check_mode)
            check(f"foreign {label} (check={check_mode}): refused, named",
                  result.returncode != 0 and row["uuid"] in out, out[-1200:])
            check(f"foreign {label} (check={check_mode}): left in place, nothing written",
                  server4.state["reservations"] == [row] and not server4.writes,
                  f"{server4.state['reservations']} {server4.writes}")

    # Kea disabled: refused, never enabled, nothing written.
    server5 = case(fresh(enabled=False))
    result, out = run(server5, root)
    check("disabled: refused with the reason", result.returncode != 0 and "not Kea-managed" in out, out[-1200:])
    check("disabled: stays disabled, nothing written", not server5.state["enabled"] and not server5.writes,
          server5.writes)

if failures:
    print("\n".join(failures))
    sys.exit(1)
print("opnsense dhcp reservation: ok")
