#!/usr/bin/env python3
"""Check that the Omada Controller's Deploy opens the device ports for controller-mode devices.

Guards against: a Deploy that reads the network devices from the wrong variable and so
opens nothing, leaving every device unable to reach the controller it was told to join.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT  # noqa: E402

ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
if not ANSIBLE.exists():
    print("omada controller device access: skipped (no ansible)")
    sys.exit(0)

PLAY = """---
- hosts: localhost
  gather_facts: false
  vars:
    instance: omada-lab
    app_config:
      app:
        device_ports:
          - {name: discovery, protocol: UDP, port: 29810}
          - {name: management, protocol: TCP, port: "29811-29817"}
    homelabinfra_config:
      infrastructure:
        network_devices:
          sw-ctl: {kind: omada, mode: controller, controller: omada-lab, address: 192.0.2.13}
          sw-other: {kind: omada, mode: controller, controller: another, address: 192.0.2.14}
          sw-alone: {kind: omada, mode: standalone, address: 192.0.2.15}
  tasks:
    - ansible.builtin.include_tasks: %s
    - ansible.builtin.copy:
        content: "{{ firewall_extra_egress | to_json }}"
        dest: %s
"""
with tempfile.TemporaryDirectory() as tmp:
    out = Path(tmp) / "out.json"
    play = Path(tmp) / "play.yml"
    play.write_text(PLAY % (ROOT / "ansible/roles/omada-controller/tasks/deploy-prepare.yml", out))
    proc = subprocess.run([str(ANSIBLE), "-i", "localhost,", "-c", "local", str(play)],
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                          env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg")})
    assert proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-400:]
    rules = json.loads(out.read_text())
assert [r["name"] for r in rules] == ["omada-sw-ctl-discovery", "omada-sw-ctl-management"], rules
assert all(r["interface_host"] == "192.0.2.13" and r["to_guest"] for r in rules), rules
print("omada controller device access: ok")
