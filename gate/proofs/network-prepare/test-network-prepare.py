#!/usr/bin/env python3
"""Proof for #1117, network logins from a workstation: prepare, bootstrap and bring-up.

Checks, in a scratch tree whose config/ is a temporary directory (so load-user-vars.yml and
HOMELABINFRA_VAULT_FILE run as on the workstation):
  - playbooks/network/prepare.yml writes config/seed/secrets.json mode 0600 with a login for
    each managed shared-login device (none for an unmanaged one or a kind with its own login
    hook), the router's three API accounts and its admin password; prints no value; and a
    second run changes nothing, byte for byte;
  - bootstrap-device.yml with no public_key installs the seed's key on a fake MikroTik, stops
    naming prepare.yml for a device the seed lacks, and refuses a differing
    homelab-infra@<name> key without changing the switch;
  - devices.yml with bring_up=true applies a fake MikroTik and checks a fake Omada switch with
    the seed logins, records host keys and the 0600 pre-change export under
    config/seed/network-devices/, records a device with no seed login as failed naming
    prepare.yml while the others run, never calls the Vaultwarden CLI and prints no secret;
  - rundeck/config-intake.py known-hosts merges the seed's known_hosts into the runner's and
    stops naming the device whose entry differs.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

import yaml  # noqa: E402

ANSIBLE = os.environ.get("GATE_ANSIBLE_PLAYBOOK",
                         str(Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"))
FAKE_ROS = ROOT / "gate/fake_routeros.py"
FAKE_OMADA = ROOT / "gate/fake_omada.py"
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


def literal(path, name):
    """A literal module-level assignment from another gate suite, so fixtures stay in one place."""
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            return ast.literal_eval(node.value)
    raise KeyError(name)


NETWORKS = literal(ROOT / "gate/test-network-devices.py", "NETWORKS")
MIKROTIK = literal(ROOT / "gate/test-network-devices.py", "DEVICE")
TABLES = literal(ROOT / "gate/test-network-devices.py", "TABLES")
OMADA = {"kind": "omada", "address": "192.0.2.13", "managed": True, "confirm_seconds": 2,
         "identity": "sw-poe-13", "management": {"network": "management"}}
NETWORKS["management"]["vlan"] = 99

tmp = tempfile.TemporaryDirectory(prefix="hli-net-prepare-")
root = Path(tmp.name)
(root / "ansible/playbooks/network").mkdir(parents=True)
for name in ("vars", "tasks", "roles"):
    (root / "ansible" / name).symlink_to(ROOT / "ansible" / name)
for playbook in ("prepare.yml", "bootstrap-device.yml", "devices.yml"):
    shutil.copy(ROOT / "ansible/playbooks/network" / playbook, root / "ansible/playbooks/network")
config = root / "config"
config.mkdir()
(config / "proxmox.yml").write_text(yaml.safe_dump({"networks": NETWORKS}))
infra = {
    "firewall": {"provider": "none", "router": {"instance": "edge"}},
    "network_devices": {
        "access-1": MIKROTIK, "sw-poe-13": OMADA,
        "zb-1": {"kind": "slzb", "address": "192.0.2.20", "managed": True},
        "unmanaged-1": {"kind": "mikrotik", "address": "192.0.2.9"},
    },
}
(config / "infrastructure.yml").write_text(yaml.safe_dump(infra))
seed = config / "seed/secrets.json"


def play(playbook, *args, env=None):
    proc = subprocess.run(
        [ANSIBLE, "-i", "localhost,", "-c", "local", f"playbooks/network/{playbook}", *args],
        cwd=root / "ansible", capture_output=True, text=True, timeout=600,
        stdin=subprocess.DEVNULL,
        env={k: v for k, v in {**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
                                **(env or {})}.items()
             if not (k in ("HOMELABINFRA_VAULT_FILE", "LAB_STATE_DIR") and k not in (env or {}))})
    return proc.returncode, proc.stdout + proc.stderr


def secret_values(doc):
    out = []
    for service in doc.values():
        for entry in service.values():
            if isinstance(entry, dict):
                out += [v for k, v in entry.items() if k not in ("username", "ssh_public_key")]
            else:
                out.append(entry)
    return [line for v in out for line in v.splitlines() if len(line) > 8 and "-----" not in line]


# prepare.yml: generation, mode, no values printed, and a no-change rerun.
code, output = play("prepare.yml")
check(code == 0, f"prepare failed:\n{output[-3000:]}")
doc = json.loads(seed.read_text())
check(oct(seed.stat().st_mode & 0o777) == "0o600", f"seed mode {oct(seed.stat().st_mode)}")
check(oct(seed.parent.stat().st_mode & 0o777) == "0o700", "seed directory is not 0700")
check(sorted(doc["network-devices"]) == ["access-1", "sw-poe-13"],
      f"device logins: {sorted(doc['network-devices'])}")
for name, login in doc["network-devices"].items():
    check(login.get("username") == "homelab-infra", f"{name}: username")
    check(login.get("ssh_private_key", "").startswith("-----BEGIN OPENSSH PRIVATE KEY-----"),
          f"{name}: private key")
    check(login.get("ssh_public_key", "").startswith("ssh-rsa ")
          and login["ssh_public_key"].endswith(f"homelab-infra@{name}"), f"{name}: public key")
    check(len(login.get("backup_password", "")) == 32, f"{name}: backup password")
for service in ("firewall-admin", "firewall", "dns"):
    check(set(doc.get(service, {})) == {"api_key", "api_secret"}
          and all(len(v) == 80 for v in doc[service].values()), f"{service} API account")
check(len(doc.get("apps", {}).get("edge", {}).get("admin_password", "")) == 40,
      "router admin password")
secrets = secret_values(doc)
check(not [s for s in secrets if s in output], "prepare printed a seed value")
before = seed.read_bytes()
code, output = play("prepare.yml")
check(code == 0 and "nothing generated" in output, f"prepare rerun:\n{output[-2000:]}")
check(seed.read_bytes() == before, "prepare rerun changed the seed file")
check(not [s for s in secrets if s in output], "prepare rerun printed a seed value")

# bootstrap-device.yml reads the seed key.
state = root / "fake-ros.json"
state.write_text(json.dumps({"host_key": "ssh-ed25519 AAAAfakekeyone",
                             "tables": TABLES, "log": []}))
ros_env = {"FAKE_ROUTEROS_STATE": str(state)}
base = ["-e", "kind=mikrotik", "-e", "bootstrap_host=192.0.2.2",
        "-e", f"network_device_ssh={FAKE_ROS}"]
code, output = play("bootstrap-device.yml", "-e", "device=access-1", *base, env=ros_env)
keys = json.loads(state.read_text())["tables"]["/user ssh-keys"]
public = doc["network-devices"]["access-1"]["ssh_public_key"].split()
check(code == 0 and len(keys) == 1 and keys[0].get("key") == public[1]
      and keys[0]["key-owner"] == "homelab-infra@access-1",
      f"bootstrap did not install the seed key: {keys}\n{output[-2000:]}")
code, output = play("bootstrap-device.yml", "-e", "device=access-1", *base, env=ros_env)
check(code == 0 and "status: unchanged" in output, f"bootstrap rerun:\n{output[-2000:]}")
code, output = play("bootstrap-device.yml", "-e", "device=nowhere-1", *base, env=ros_env)
check(code != 0 and "no login for nowhere-1" in output and "prepare.yml" in output,
      f"bootstrap without a seed login:\n{output[-2000:]}")
log_before = json.loads(state.read_text())["log"]
code, output = play("bootstrap-device.yml", "-e", "device=access-1", *base,
                    "-e", "public_key='ssh-rsa AAAAotherkey homelab-infra@access-1'", env=ros_env)
after = json.loads(state.read_text())
check(code != 0 and "access-1 already holds a key named homelab-infra@access-1" in output,
      f"bootstrap over a differing key:\n{output[-2000:]}")
check(after["tables"]["/user ssh-keys"] == keys and not [
      s for _, s in after["log"][len(log_before):] if not s.startswith(":")
      and "print" not in s and " get]" not in s], "a refused bootstrap changed the switch")

# devices.yml bring-up: seed logins, no Vaultwarden, seed state directory. The coordinator
# leaves: its kind reaches the device over HTTP, which no fake stands in for here.
del infra["network_devices"]["zb-1"]
(config / "infrastructure.yml").write_text(yaml.safe_dump(infra))
# Every Vaultwarden write goes through the bw CLI; a recording stand-in proves none happens.
fake_bin = root / "bin"
fake_bin.mkdir()
bw_calls = root / "bw-calls"
(fake_bin / "bw").write_text(f"#!/bin/sh\necho \"$*\" >> {bw_calls}\nexit 1\n")
(fake_bin / "bw").chmod(0o755)
ros_env = {**ros_env, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
del doc["network-devices"]["sw-poe-13"]
partial = root / "partial-seed.json"
partial.write_text(json.dumps(doc))
partial.chmod(0o600)
code, output = play("devices.yml", "-e", "bring_up=true", "-e", "mode=apply",
                    "-e", f"network_device_ssh={FAKE_ROS}",
                    env={**ros_env, "HOMELABINFRA_VAULT_FILE": str(partial)})
check(code != 0 and "sw-poe-13:" in output and "prepare.yml" in output,
      f"bring-up did not report the device without a login:\n{output[-3000:]}")
check("access-1" in output and "status: applied" in output,
      f"bring-up did not apply access-1:\n{output[-3000:]}")
check(not bw_calls.exists() and "bitwarden/upsert-item.yml for" not in output,
      "bring-up reached a Vaultwarden write (upsert-item.yml or the bw CLI)")
state_dir = config / "seed/network-devices"
known = state_dir / "known_hosts"
check(known.is_file() and "hli-access-1 " in known.read_text(), "no host key recorded")
exports = list((state_dir / "access-1/exports").glob("*.rsc"))
check(len(exports) == 1 and oct(exports[0].stat().st_mode & 0o777) == "0o600",
      f"pre-change export: {exports}")
check(not [s for s in secrets if s in output], "bring-up printed a seed value")

omada_state = root / "fake-omada.json"
sys.path.insert(0, str(FAKE_OMADA.parent))
import fake_omada  # noqa: E402

running = fake_omada.factory()
running["mgmt"]["vlan"] = 99
running["gateway"] = "192.0.2.1"
running["vlans"] = [1, 99]
running["ports"]["ten-gigabitEthernet 1/0/9"] = {"member": {"99": "tagged", "1": "untagged"},
                                                 "pvid": 99, "poe": True}
omada_state.write_text(json.dumps({"host_key": "ssh-rsa AAAAfakekeyone", "running": running,
                                   "startup": running, "log": []}))
code, output = play("devices.yml", "-e", "bring_up=true", "-e", "device=sw-poe-13",
                    "-e", f"network_device_ssh={FAKE_OMADA}",
                    env={"FAKE_OMADA_STATE": str(omada_state), "HOMELABINFRA_VAULT_FILE": str(seed),
                         "PATH": ros_env["PATH"]})
check(code == 0 and "identity: set name" in output, f"bring-up check of Omada:\n{output[-3000:]}")
check("hli-sw-poe-13 " in known.read_text(), "no Omada host key recorded")
check(not [s for s in secrets if s in output], "Omada bring-up printed a seed value")
check(not bw_calls.exists() and "bitwarden/upsert-item.yml for" not in output,
      "Omada bring-up reached a Vaultwarden write")

# The runner takes the seed's known_hosts, keeping its own entries and refusing a conflict.
intake = [sys.executable, str(ROOT / "rundeck/config-intake.py"), "known-hosts"]
runner = root / "runner_known_hosts"
runner.write_text("hli-old-1 ssh-ed25519 AAAAold\n")
proc = subprocess.run([*intake, str(known), str(runner)], capture_output=True, text=True)
merged = runner.read_text()
check(proc.returncode == 0 and "hli-old-1" in merged and "hli-access-1" in merged
      and "hli-sw-poe-13" in merged, f"known-hosts merge: {proc.stdout}{proc.stderr}\n{merged}")
check(oct(runner.stat().st_mode & 0o777) == "0o600", "merged known_hosts is not 0600")
proc = subprocess.run([*intake, str(known), str(runner)], capture_output=True, text=True)
check(proc.returncode == 0 and runner.read_text() == merged, "known-hosts merge is not stable")
runner.write_text("hli-access-1 ssh-ed25519 AAAAdifferent\n")
proc = subprocess.run([*intake, str(known), str(runner)], capture_output=True, text=True)
check(proc.returncode != 0 and "access-1" in proc.stderr
      and runner.read_text() == "hli-access-1 ssh-ed25519 AAAAdifferent\n",
      f"known-hosts conflict: {proc.returncode} {proc.stderr}")

boot = (ROOT / "rundeck/bootstrap-rundeck.sh").read_text()
check("seed/network-devices/known_hosts" in boot and "config-intake.py\" \\\n       known-hosts" in boot
      and "$LAB_ETC/state/network-devices/known_hosts" in boot,
      "bootstrap-rundeck.sh does not merge the seed known_hosts into the runner's")

tmp.cleanup()
if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network prepare: ok")
