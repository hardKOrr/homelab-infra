#!/usr/bin/env python3
"""Check Bootstrap Platform's step order and its optional-baseline switches.

Guards against: the playbook header, the job description and the imports disagreeing on
the steps or their order, a baseline running that config leaves off (or skipping one it
turns on) without saying so, and a baseline landing after Ntfy.
"""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

import sys; from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

REPO = ROOT
PLAYBOOK = REPO / "ansible/playbooks/bootstrap.yml"
JOB = REPO / "rundeck/jobs/bootstrap.yaml"
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
# Each step's import; Caddy and Vaultwarden come first, the rest follow the gate play.
IMPORTS = {
    "Caddy": "apps/caddy.yml",
    "Vaultwarden": "apps/vaultwarden.yml",
    "Proxmox node networking": "network/node-network.yml",
    "Network devices": "network/devices.yml",
    "Proxmox host firewall": "maintenance/reconcile-proxmox-host-firewall.yml",
    "OPNsense base rules": "maintenance/reconcile-firewall-base.yml",
    # The DNS provider's step, then the notifications provider's, both the generic bootstrap step.
    "Ntfy": ["provider.yml", "provider.yml"],
    "Authentik": "apps/authentik.yml",
    "Uptime Kuma": "apps/uptime-kuma.yml",
    "Prometheus + Grafana": "apps/observability.yml",
    "PBS": "apps/pbs.yml",
}
failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL {label}" + (f"\n{detail}" if detail else ""))


def steps(lines):
    found = []
    for line in lines:
        match = re.match(r"^\s*(?:#\s*)?(\d+)\. (.+?) — ", line)
        if match:
            found.append((int(match.group(1)), match.group(2).strip()))
    return found


def test_order():
    for method in ("native", "docker"):
        provision = REPO / f"ansible/roles/pbs/tasks/provision-{method}.yml"
        check(f"PBS {method} provisioning remains available to bootstrap",
              bool(yaml.safe_load(provision.read_text())))
    header = []
    for line in PLAYBOOK.read_text().splitlines():
        if line == "---":
            continue
        if not line.startswith("#"):
            break
        header.append(line)
    job = yaml.safe_load(JOB.read_text())[0]["description"].splitlines()
    header_steps, job_steps = steps(header), steps(job)
    check("the header numbers its steps 1..n",
          [n for n, _ in header_steps] == list(range(1, len(header_steps) + 1)), header_steps)
    check("the header and the job description list the same steps in the same order",
          header_steps == job_steps, f"header {header_steps}\njob    {job_steps}")
    plays = yaml.safe_load(PLAYBOOK.read_text())
    imports = [play["import_playbook"] for play in plays if "import_playbook" in play]
    expected = []
    for _, name in header_steps:
        step = IMPORTS.get(name, f"<unknown step {name}>")
        expected.extend(step if isinstance(step, list) else [step])
    check("the playbook imports the steps in the header's order", imports == expected,
          f"imports  {imports}\nexpected {expected}")
    devices = next(p for p in plays if p.get("import_playbook") == "network/devices.yml")
    check("network devices run in apply mode for all devices",
          devices.get("vars") == {"device": "all", "mode": "apply"}, devices)


def decide_play():
    plays = yaml.safe_load(PLAYBOOK.read_text())
    return next(p for p in plays if p.get("name") == "Bootstrap | Decide which baselines run")


def run_decision(config):
    play = decide_play()
    play["pre_tasks"] = [{"ansible.builtin.set_fact": {"homelabinfra_config": config}}]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "play.yml"
        path.write_text(yaml.safe_dump([play]))
        env = dict(os.environ, ANSIBLE_CONFIG=str(REPO / "ansible/ansible.cfg"),
                   ANSIBLE_NOCOLOR="1")
        result = subprocess.run([str(ANSIBLE), "-i", "localhost,", "-c", "local", str(path)],
                                capture_output=True, text=True, env=env)
    return result, " ".join((result.stdout + result.stderr).split())


def test_switches():
    result, text = run_decision({"proxmox": {}, "infrastructure": {
        "network_devices": {"switch": {"managed": False}, "bare": None}}})
    check("nothing enabled: the decision play succeeds", result.returncode == 0, text[-2000:])
    for line in ("Proxmox node networking: skipped (proxmox.node_network.enabled is not true)",
                 "Network devices: skipped (no network_devices entry sets managed: true)",
                 "Proxmox host firewall: skipped (proxmox.firewall.enabled is not true)",
                 "OPNsense base rules: skipped (firewall.base.enabled is not true)"):
        check(f"nothing enabled: reports '{line.split(':')[0]}' as skipped", line in text)

    result, text = run_decision({
        "proxmox": {"node_network": {"enabled": True}, "firewall": {"enabled": True}},
        "infrastructure": {"network_devices": {"switch": {"managed": True}},
                           "firewall": {"base": {"enabled": True}}}})
    check("everything enabled: the decision play succeeds", result.returncode == 0, text[-2000:])
    for name in ("Proxmox node networking: runs", "Network devices: runs (apply, all)",
                 "Proxmox host firewall: runs", "OPNsense base rules: runs"):
        check(f"everything enabled: reports '{name}'", name in text)


def main():
    if not ANSIBLE.exists():
        print(f"bootstrap platform test: {ANSIBLE} is missing", file=sys.stderr)
        return 1
    test_order()
    test_switches()
    if failures:
        print(f"bootstrap platform test: {len(failures)} failure(s)")
        return 1
    print("bootstrap platform test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
