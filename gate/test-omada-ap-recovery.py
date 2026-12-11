#!/usr/bin/env python3
"""An Omada EAP's move back to standalone survives a failure partway (roles/network-omada/tasks).

Runs reconcile-ap.yml and its included tasks under Ansible against the fake controller, fake AP
and fake Kea (gate/fake_omada_controller_ap.py, fake_omada_ap.py, fake_kea.py), with the entry
giving neither `mac` nor `bootstrap_from`. Only the controller's configuration and login lookup
are replaced by fixed facts. Checks: when the reservation fails the AP is not forgotten and the
retry completes the whole move; when the bootstrap fails after the forget, the next apply (the
controller no longer holds the AP) reserves nothing new, sets the login from the runner and applies
the standalone configuration; a check run of the move reads Kea, reports the reservation it would add, and refuses a foreign
reservation or disabled Kea as the apply would, writing nothing.

Guards against: a forgotten factory AP that no later run can bring back, because the discovered
MAC was lost or the recovery depended on `bootstrap_from` or `mac`.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_omada_ap  # noqa: E402
from fake_kea import serve as serve_kea  # noqa: E402
from fake_omada_controller_ap import FakeApController  # noqa: E402

ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
LOGIN = {"username": "homelab-infra", "password": "ap-login-password-material"}
CTL_PASSWORD = "controller-secret-pw"
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


tmp = Path(tempfile.mkdtemp(prefix="hli-omada-recovery-"))
# The role's own tasks and files, with only the controller lookups of
# reconcile-ap-controller.yml replaced by fixed facts.
role = tmp / "ansible/roles/network-omada"
shutil.copytree(ROOT / "ansible/roles/network-omada/tasks", role / "tasks")
shutil.copytree(ROOT / "ansible/roles/network-omada/files", role / "files",
                ignore=shutil.ignore_patterns("__pycache__"))
(tmp / "ansible/tasks").symlink_to(ROOT / "ansible/tasks")
(role / "tasks/reconcile-ap-controller.yml").write_text("""---
- ansible.builtin.set_fact:
    _omada_ctl_url: "{{ fake_controller_url }}"
    _omada_ctl_login: {admin_user: homelab-infra, admin_password: %s}
    _omada_others: []
    network_device_ssid_passphrases: {Home: home-passphrase-material}
  no_log: true
- ansible.builtin.include_tasks: reconcile-ap-controller-run.yml
""" % CTL_PASSWORD)

ap = {"login": dict(LOGIN), "rows": {"0": [], "1": []}, "l3": True}
fake_ap = fake_omada_ap.Fake(ap)
ap_port = fake_ap.start()
ctl = FakeApController(ap, address="127.0.0.1", password=CTL_PASSWORD)
kea_state = {"enabled": True, "interfaces": {"lan": True}, "subnets": [], "reservations": [],
             "serial": 1}
kea = serve_kea(kea_state)
threading.Thread(target=kea.serve_forever, daemon=True).start()

ENTRY = {"kind": "omada", "type": "ap", "managed": True, "address": "127.0.0.1",
         "https_port": ap_port, "controller": "omada-controller", "controller_address": "192.0.2.50", "identity": "ap-wall",
         "ssids": {"Home": {"network": "iot"}}}


def run(entry_mode, mode="apply", confirm=True, rejoin=10):
    kea.calls.clear()
    kea.writes.clear()
    entry = {**ENTRY, "mode": entry_mode}
    if entry_mode == "standalone":
        del entry["identity"]  # a standalone AP's web interface cannot rename it
    play = [{
        "hosts": "localhost", "gather_facts": False,
        "vars": {
            "role_path": str(role), "fake_controller_url": ctl.url,
            "network_device_name": "ap-wall", "network_device": entry,
            "network_device_mode": mode, "network_device_login": LOGIN,
            "network_device_state_dir": str(tmp / "state"), "network_device_bring_up": False,
            "network_device_confirm_mode_change": confirm, "network_device_rejoin_seconds": rejoin,
            "homelabinfra_config": {
                "networks": {"iot": {"vlan": 30, "cidr": "192.0.2.0/24"},
                             "management": {"cidr": "127.0.0.0/8", "gateway": "127.0.0.2"}},
                "infrastructure": {"network_devices": {"ap-wall": entry},
                                   "firewall": {"interfaces": [{"cidr": "127.0.0.0/8", "interface": "lan"}]}}},
            "homelabinfra_infra": {"domain": "example.test", "firewall": {
                "provider": "opnsense", "host": f"http://127.0.0.1:{kea.server_port}",
                "validate_certs": False}},
            "homelabinfra_vault": {
                "firewall-admin": {"api_key": "fixture-admin-key", "api_secret": "fixture-admin-secret"},
                "network-devices": {"ap-wall": {"ssid/Home": "home-passphrase-material"}}}},
        "tasks": [{"ansible.builtin.include_tasks": str(role / "tasks/reconcile-ap.yml")}]}]
    path = tmp / "play.yml"
    path.write_text(yaml.safe_dump(play))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                            capture_output=True, text=True, check=False,
                            env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
                                 "OMADA_AP_PAUSE": "0.01", "ANSIBLE_FORCE_COLOR": "0"})
    out = result.stdout + result.stderr
    check(CTL_PASSWORD not in out and LOGIN["password"] not in out, "a secret reached the output")
    return result.returncode, out


def reserved():
    return [r["ip_address"] for r in kea_state["reservations"]]


code, out = run("controller")
check(code == 0 and ctl.state["adopted"], f"adopt: {code} {out[-1500:]}")

# A check of the move reads Kea, reports the concrete reservation and writes nothing.
code, out = run("standalone", mode="check")
check(code == 0 and "reserve 127.0.0.1 for aa:bb:cc:00:00:31" in out and not kea.writes and not reserved()
      and "POST dhcpv4/search_reservation" in kea.calls and "POST service/reconfigure" not in kea.calls
      and ctl.state["adopted"], f"check: {code} {kea.calls} {kea.writes} {out[-1500:]}")

# A reservation that is not ours stops the check as it would the apply.
kea_state["reservations"].append({"uuid": "foreign", "subnet": "s1", "ip_address": "127.0.0.1",
                                  "hw_address": "aa:bb:cc:00:00:99", "description": "printer"})
for mode in ("check", "apply"):
    code, out = run("standalone", mode=mode)
    check(code != 0 and "foreign" in out and ctl.state["adopted"] and not kea.writes,
          f"foreign reservation ({mode}): {code} adopted={ctl.state['adopted']} {kea.writes} {out[-800:]}")
kea_state["reservations"] = []

# Kea disabled stops the check too.
kea_state["enabled"] = False
code, out = run("standalone", mode="check")
check(code != 0 and "not Kea-managed" in out and not kea.writes, f"Kea disabled: {code} {out[-800:]}")
kea_state["enabled"] = True

# The reservation fails: the AP is still adopted; the retry completes the whole move.
kea_state["add_reservation_failures"] = 1
code, out = run("standalone")
check(code != 0 and ctl.state["adopted"] and not reserved(),
      f"reservation failure: {code} adopted={ctl.state['adopted']} {out[-1500:]}")
code, out = run("standalone")
check(code == 0 and not ctl.state["adopted"] and reserved() == ["127.0.0.1"]
      and ap["login"]["username"] == LOGIN["username"],
      f"retry after the reservation failure: {code} {reserved()} {out[-1500:]}")
code, out = run("standalone")
check(code == 0 and not kea.writes, f"stable after the move: {code} {kea.writes} {out[-800:]}")

# The bootstrap fails after the forget: the next apply finishes from the runner alone.
code, out = run("controller")
check(code == 0 and ctl.state["adopted"], f"adopt again: {code} {out[-1200:]}")
ctl.stay_down = True
code, out = run("standalone", rejoin=10)
check(code != 0 and not ctl.state["adopted"] and ap.get("down"),
      f"bootstrap failure: {code} adopted={ctl.state['adopted']} {out[-1500:]}")
ap["down"] = False
code, out = run("standalone")
check(code == 0 and ap["login"]["username"] == LOGIN["username"] and not ctl.state["adopted"]
      and "left half done" in out, f"resume: {code} {out[-1500:]}")
code, out = run("standalone")
check(code == 0 and not kea.writes, f"stable after the resume: {code} {kea.writes} {out[-800:]}")

fake_ap.stop()
ctl.stop() if hasattr(ctl, "stop") else None
kea.shutdown()
shutil.rmtree(tmp, ignore_errors=True)
if failures:
    print("\n".join(failures))
    sys.exit(1)
print("omada ap recovery: ok")
