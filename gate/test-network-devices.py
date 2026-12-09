#!/usr/bin/env python3
"""Check and apply a MikroTik switch against a fake RouterOS SSH session.

Checks: check mode reports each difference and changes nothing; a change to the runner's
management path is refused before anything changes; an unmanaged device is refused without
a connection; VLAN IDs come only from networks:; apply saves a private export and a
password-protected backup, adds the rollback scheduler entry before the first change and
removes it only after a fresh login confirms reach; a lost reach leaves the entry in place;
a withheld confirmation leaves it too; a second apply reports no change; a changed host key
stops the run; no secret reaches the output; the bootstrap play's engine installs the
runner key once, and refuses unchanged a stored key of that name it cannot prove is the given
one (metadata only, or a different fingerprint); the shared playbook names no device kind.

Guards against: a switch change that cuts the runner off, or one with no rollback armed.
"""

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

ENGINE = ROOT / "ansible/roles/network-mikrotik/files/routeros.py"
FAKE = ROOT / "gate/fake_routeros.py"
SECRET_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake-private-key-material\n-----END OPENSSH PRIVATE KEY-----"
BACKUP_PASSWORD = "fake-backup-password-0123456789"
failures = []

NETWORKS = {
    "default": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1", "bridge": "vmbr0",
                "dns_servers": ["192.0.2.1"]},
    "management": {"vlan": 99},
    "servers": {"vlan": 20, "cidr": "198.51.100.0/24", "gateway": "198.51.100.1"},
    "management-alt": {"vlan": 99, "gateway": "192.0.2.254"},
}

DEVICE = {
    "kind": "mikrotik", "address": "192.0.2.2", "managed": True,
    "rollback_seconds": 60, "confirm_seconds": 2,
    "identity": "access-1",
    "management": {"network": "management", "interface": "mgmt", "bridge": "bridge"},
    "bridges": {"bridge": {"vlan-filtering": True}},
    "ports": {"sfp1": {}, "ether2": {"pvid": "servers"}},
    "vlans": {"management": {"tagged": ["bridge", "sfp1"]},
              "servers": {"tagged": ["sfp1"], "untagged": ["ether2"]}},
    "services": {"telnet": {"disabled": True}},
}

TABLES = {
    "/system identity": {"name": "MikroTik"},
    "/ip address": [{".id": "*1", "address": "192.0.2.2/24", "interface": "mgmt"}],
    "/interface vlan": [{".id": "*1", "name": "mgmt", "interface": "bridge", "vlan-id": 99}],
    "/interface bridge": [{".id": "*1", "name": "bridge", "vlan-filtering": True, "pvid": 1}],
    "/interface bridge port": [
        {".id": "*1", "interface": "sfp1", "bridge": "bridge", "pvid": 1},
        {".id": "*2", "interface": "ether2", "bridge": "bridge", "pvid": 1},
        {".id": "*3", "interface": "ether3", "bridge": "bridge", "pvid": 1},
    ],
    "/interface bridge vlan": [
        {".id": "*1", "bridge": "bridge", "vlan-ids": [99], "tagged": ["bridge", "sfp1"],
         "untagged": []},
        {".id": "*2", "bridge": "bridge", "vlan-ids": [1], "tagged": [],
         "untagged": ["sfp1"], "dynamic": True},
    ],
    "/ip route": [
        {".id": "*1", "dst-address": "0.0.0.0/0", "gateway": "192.0.2.1", "active": True},
        {".id": "*2", "dst-address": "192.0.2.0/24", "gateway": "mgmt", "dynamic": True,
         "active": True},
    ],
    "/ip arp": [{".id": "*1", "address": "192.0.2.1", "mac-address": "02:00:00:00:00:01",
                 "interface": "mgmt"}],
    "/interface bridge host": [{"mac-address": "02:00:00:00:00:01", "on-interface": "sfp1",
                                "vid": 99, "bridge": "bridge"}],
    "/ip service": [{".id": "*1", "name": "telnet", "disabled": False, "port": 23},
                    {".id": "*2", "name": "ssh", "disabled": False, "port": 22}],
    "/system scheduler": [], "/file": [], "/user": [], "/user ssh-keys": [],
}


def check(condition, message):
    if not condition:
        failures.append(message)


class Lab:
    def __init__(self, tables=None, host_key="ssh-ed25519 AAAAfakekeyone"):
        self.dir = tempfile.TemporaryDirectory(prefix="hli-net-test-")
        self.state_file = Path(self.dir.name) / "fake.json"
        self.state_dir = Path(self.dir.name) / "state"
        self.save({"host_key": host_key, "tables": copy.deepcopy(tables or TABLES), "log": []})

    def save(self, state):
        self.state_file.write_text(json.dumps(state))

    def state(self):
        return json.loads(self.state_file.read_text())

    def run(self, mode, device=None, *extra):
        payload = {"name": "access-1", "device": device or DEVICE, "networks": NETWORKS}
        env = {**os.environ, "FAKE_ROUTEROS_STATE": str(self.state_file),
               "ROUTEROS_SSH_KEY": SECRET_KEY.replace("\n", "\r\n"),  # as Vaultwarden returns it
                "ROUTEROS_BACKUP_PASSWORD": BACKUP_PASSWORD}
        proc = subprocess.run(
            [sys.executable, str(ENGINE), mode, "--state-dir", str(self.state_dir),
             "--runner-address", "203.0.113.10", "--ssh", str(FAKE), *extra],
            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60)
        for secret in (BACKUP_PASSWORD, "fake-private-key-material"):
            check(secret not in proc.stdout + proc.stderr, f"{mode}: a secret reached the output")
        return proc.returncode, json.loads(proc.stdout)

    def statements(self):
        return [s for _, s in self.state()["log"]]


def changes_in(statements):
    return [s for s in statements
            if s.split(" add ")[0] != s or " set " in s or " remove " in s]


def config_changes(statements):
    return [s for s in changes_in(statements)
            if not s.startswith(("/system scheduler", "/file", "/system backup"))]


# Check mode reports every difference and changes nothing.
lab = Lab()
code, result = lab.run("plan")
check(code == 0, f"plan exit {code}: {result}")
expected = {
    "identity: set name MikroTik -> access-1",
    "ports ether2: set pvid 1 -> 20",
    "ports ether3: remove (not in config)",
    "services telnet: set disabled no -> yes",
}
check(expected <= set(result["changes"]), f"plan changes: {result['changes']}")
check(any(c.startswith("vlans bridge 20: add") for c in result["changes"]),
      f"plan misses the servers VLAN: {result['changes']}")
check(not any("vlans bridge 1" in c for c in result["changes"]),
      "plan tried to remove a dynamic bridge VLAN entry")
check(result["status"] == "differs" and not result["refused"], f"plan status: {result}")
check(not changes_in(lab.statements()), f"plan changed the switch: {lab.statements()}")

# An undeclared section is not read for differences and never changed.
check(not any(c.startswith("clock") or c.startswith("ntp") for c in result["changes"]),
      "plan reported an undeclared section")

# A change to the port the runner reaches management through is refused before any change.
lab = Lab()
device = copy.deepcopy(DEVICE)
device["ports"]["sfp1"] = {"pvid": "servers"}
device["vlans"]["management"] = {"tagged": ["bridge"]}
code, result = lab.run("apply", device)
check(code == 3, f"management-path change exit {code}")
check(any("sfp1" in r and "pvid" in r for r in result["refused"]),
      f"refusal does not name the uplink port change: {result['refused']}")
check(any("management VLAN 99" in r for r in result["refused"]),
      f"refusal does not name the management VLAN change: {result['refused']}")
check(not changes_in(lab.statements()), "a refused apply changed the switch")
check(not (lab.state_dir / "access-1").exists(), "a refused apply saved an export")

for name, edit in {
    "management address": lambda d: d.update(address="192.0.2.3"),
    "management route": lambda d: d["management"].update(network="management-alt"),
    # The uplink stays a member but untagged: same member set, management traffic lost.
    "management VLAN untagged on the uplink": lambda d: d["vlans"].update(
        management={"tagged": ["bridge"], "untagged": ["sfp1"]}),
    "management VLAN disabled": lambda d: d["vlans"].update(
        management={"tagged": ["bridge", "sfp1"], "disabled": True}),
}.items():
    lab = Lab()
    device = copy.deepcopy(DEVICE)
    edit(device)
    code, result = lab.run("apply", device)
    check(code == 3 and result["refused"], f"{name} change was not refused: {code} {result}")
    if name.startswith("management VLAN"):
        check(any("management VLAN 99" in r for r in result["refused"]),
              f"{name} refusal does not name the management VLAN: {result['refused']}")
    check(not changes_in(lab.statements()), f"refused {name} change touched the switch")

# An unmanaged device is refused before any connection, in either mode.
for managed in (False, None):
    lab = Lab()
    device = {k: v for k, v in DEVICE.items() if k != "managed"}
    if managed is not None:
        device["managed"] = managed
    for mode in ("plan", "apply"):
        code, result = lab.run(mode, device)
        check(code == 3 and "not managed" in result.get("error", ""),
              f"unmanaged {mode} not refused: {code} {result}")
    check(lab.state().get("connections", 0) == 0, "an unmanaged device was contacted")

# VLAN IDs come only from networks:.
for name, edit in {
    "numeric pvid": lambda d: d["ports"].update(ether2={"pvid": 20}),
    "vlan-ids in a port": lambda d: d["ports"].update(ether2={"vlan-ids": "20"}),
    "unknown network": lambda d: d["vlans"].update(storage={"tagged": ["sfp1"]}),
    "vlan-id in a menu": lambda d: d.update(menus={"/interface ethernet switch qos profile": {
        "items": [{"name": "x", "vlan-id": 5}]}}),
    "firewall menu": lambda d: d.update(menus={"/ip firewall filter": {"items": []}}),
}.items():
    lab = Lab()
    device = copy.deepcopy(DEVICE)
    edit(device)
    code, result = lab.run("plan", device)
    check(code == 3 and "error" in result, f"{name} was accepted: {code} {result}")

# Apply arms the rollback before the first change and disarms it only after reach.
lab = Lab()
code, result = lab.run("apply")
check(code == 0 and result["status"] == "applied", f"apply: {code} {result}")
log = lab.state()["log"]
order = [s for _, s in log]
backup_at = next(i for i, s in enumerate(order) if s.startswith("/system backup save"))
added_at = next(i for i, s in enumerate(order) if s.startswith("/system scheduler add"))
first_change = next(i for i, s in enumerate(order) if s in config_changes(order))
removed_at = next(i for i, s in enumerate(order) if s.startswith("/system scheduler remove"))
reach = [i for i, (conn, s) in enumerate(log) if s == ':put "HLI-REACH"'
         and conn > log[first_change][0]]
check(backup_at < added_at < first_change, f"rollback not armed before the change: {order}")
check(reach and reach[0] < removed_at, "scheduler removed before reach was confirmed")
check(f'password="{BACKUP_PASSWORD}"' in order[backup_at], "backup saved without the password")
check("interval=60s" in order[added_at] and "/system backup load" in order[added_at],
      f"scheduler entry does not load the backup after rollback_seconds: {order[added_at]}")
check(any(s.startswith("/file remove") for s in order[removed_at:]), "backup file not removed")
state = lab.state()
check(not state["tables"]["/system scheduler"], "scheduler entry left after a confirmed apply")
check(not state["tables"]["/file"], "backup file left after a confirmed apply")
exports = list((lab.state_dir / "access-1" / "exports").glob("*.rsc"))
check(len(exports) == 1 and (exports[0].stat().st_mode & 0o077) == 0,
      f"pre-change export missing or readable by others: {exports}")
check(result.get("export") and "fake export" not in json.dumps(result),
      "export content reached the output")
check(state["tables"]["/system identity"]["name"] == "access-1", "identity not applied")
check(not any(p["interface"] == "ether3" for p in state["tables"]["/interface bridge port"]),
      "undeclared bridge port not removed")
known = (lab.state_dir / "known_hosts").read_text()
check(known == "hli-access-1 ssh-ed25519 AAAAfakekeyone\n", f"host key not recorded: {known!r}")

# A second apply with unchanged config reports no change and arms nothing.
before = len(lab.state()["log"])
code, result = lab.run("apply")
again = [s for _, s in lab.state()["log"]][before:]
check(code == 0 and result["status"] == "unchanged" and not result["changes"],
      f"second apply: {code} {result}")
check(not changes_in(again), f"second apply touched the switch: {again}")

# A changed host key stops the run before anything is sent.
state = lab.state()
state["host_key"] = "ssh-ed25519 AAAAimpostor"
lab.save(state)
before = len(state["log"])
code, result = lab.run("plan")
check(code == 3 and "host key" in result.get("error", ""), f"changed key accepted: {result}")
check(len(lab.state()["log"]) == before, "commands ran on a host with a changed key")

# A pinned key in config is used instead of first contact, and a mismatch is refused.
lab = Lab()
code, result = lab.run("plan", {**DEVICE, "ssh_host_key": "ssh-ed25519 AAAAotherkey"})
check(code == 3 and "host key" in result.get("error", ""), f"pinned mismatch accepted: {result}")
code, result = lab.run("plan", {**DEVICE, "ssh_host_key": "ssh-ed25519 AAAAfakekeyone"})
check(code == 0, f"pinned match refused: {result}")
check(not (lab.state_dir / "known_hosts").exists(), "a pinned key was also recorded")

# Without reach after the change, the scheduler entry stays to load the backup.
lab = Lab()
state = lab.state()
state["cut_after_change"] = True
lab.save(state)
code, result = lab.run("apply")
order = lab.statements()
check(code == 2 and "hli-rollback" in result.get("error", ""), f"lost reach: {code} {result}")
check(not any(s.startswith("/system scheduler remove") for s in order),
      "scheduler entry removed although reach was never confirmed")
check(lab.state()["tables"]["/system scheduler"], "scheduler entry missing after lost reach")

# A withheld confirmation leaves the rollback armed.
lab = Lab()
code, result = lab.run("apply", None, "--withhold-confirmation")
check(code == 0 and result["status"] == "confirmation withheld", f"withheld: {result}")
check(lab.state()["tables"]["/system scheduler"], "withheld confirmation removed the entry")
code, result = lab.run("apply")
check(code == 3 and "earlier run" in result.get("error", ""),
      f"apply ran over a pending rollback: {result}")

# Bootstrap installs the runner's public key as homelab-infra once.
lab = Lab()
pub = Path(lab.dir.name) / "runner.pub"
pub.write_text("ssh-rsa AAAAfakepublic old-comment\n")
argv = [sys.executable, str(ENGINE), "bootstrap", "--host", "192.0.2.2", "--name", "access-1",
        "--public-key-file", str(pub), "--ssh", str(FAKE), "--scp", str(FAKE)]
env = {**os.environ, "FAKE_ROUTEROS_STATE": str(lab.state_file)}
for attempt in (1, 2):
    proc = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
    result = json.loads(proc.stdout)
    check(proc.returncode == 0, f"bootstrap {attempt}: {result}")
    check(result["status"] == ("changed" if attempt == 1 else "unchanged"),
          f"bootstrap {attempt} status: {result}")
keys = lab.state()["tables"]["/user ssh-keys"]
check(len(keys) == 1 and keys[0]["key-owner"] == "homelab-infra@access-1",
      f"bootstrap keys: {keys}")
check([u["group"] for u in lab.state()["tables"]["/user"]] == ["full"], "bootstrap user")

# A stored key of that name is the given one only by key material or fingerprint: a
# metadata-only entry (same type and size, as two unrelated RSA 4096 keys have) is refused,
# like a differing fingerprint, before anything changes; a matching fingerprint is kept.
sys.path.insert(0, str(ENGINE.parent))
import routeros as engine  # noqa: E402

keys_tmp = tempfile.TemporaryDirectory(prefix="hli-net-keys-")
keydir = Path(keys_tmp.name)
subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", "", "-C", "x",
                "-f", str(keydir / "seed")], check=True)
seed_body = (keydir / "seed.pub").read_text().split()[1]
stored_user = {".id": "*U1", "name": "homelab-infra", "group": "full", "disabled": False}
for label, extra, accepted in (
        ("metadata only", {"key-type": "rsa", "bits": "4096"}, False),
        ("other fingerprint", {"fingerprint": "SHA256:" + "A" * 43}, False),
        ("same fingerprint", {"fingerprint": "SHA256:" + engine.key_fingerprint(seed_body)}, True)):
    tables = copy.deepcopy(TABLES)
    tables["/user"] = [dict(stored_user, group="read")]
    tables["/user ssh-keys"] = [{".id": "*K1", "user": "homelab-infra",
                                 "key-owner": "homelab-infra@access-1", **extra}]
    lab = Lab(tables)
    proc = subprocess.run([*argv[:argv.index("--public-key-file") + 1], str(keydir / "seed.pub"),
                           "--ssh", str(FAKE), "--scp", str(FAKE)],
                          capture_output=True, text=True, timeout=60,
                          env={**os.environ, "FAKE_ROUTEROS_STATE": str(lab.state_file)})
    result = json.loads(proc.stdout)
    changed = changes_in(lab.statements())
    if accepted:
        check(proc.returncode == 0 and lab.state()["tables"]["/user ssh-keys"] == tables["/user ssh-keys"],
              f"bootstrap over {label}: {result}")
    else:
        check(proc.returncode == 3 and "access-1 already holds a key named" in result.get("error", "")
              and not changed and lab.state()["tables"] == tables,
              f"bootstrap over {label} was not refused unchanged: {result} {changed}")

# The documented example compiles, defaults to unmanaged and uses documentation addresses.
sys.path.insert(0, str(ENGINE.parent))
import ipaddress  # noqa: E402
import yaml  # noqa: E402
import routeros_model  # noqa: E402

text = (ROOT / "config.example/infrastructure.yml").read_text()
block = text[text.index("# network_devices:"):]
example = yaml.safe_load("\n".join(line[2:] for line in block.splitlines()
                                    if line.startswith("# ") or line == "#"))
proxmox = (ROOT / "config.example/proxmox.yml").read_text()
management = proxmox[proxmox.index("  # management:"):].split("\n\n")[0]
networks = {"default": {"cidr": "192.168.1.0/24", "gateway": "192.168.1.1"},
            "personal": {"vlan": 20},
            **yaml.safe_load("\n".join(line.replace("  # ", "", 1)
                                        for line in management.splitlines()))}
for name, entry in example["network_devices"].items():
    check(entry.get("managed") is False, f"example {name} is managed")
    check(ipaddress.ip_address(entry["address"]) in ipaddress.ip_network("192.0.2.0/24"),
          f"example {name} does not use a documentation address")
    if entry.get("kind") == "slzb":
        sys.path.insert(0, str(ROOT / "ansible/roles/network-slzb/files"))
        import slzb_model  # noqa: E402
        want = slzb_model.compile_desired(entry, networks, "v3.4.7")
        check(want["thread"] and want["network"] == "iot", f"example {name} compiled to {want}")
        continue
    if entry.get("kind") == "omada":
        sys.path.insert(0, str(ROOT / "ansible/roles/network-omada/files"))
        import omada_ap_model  # noqa: E402
        import omada_model  # noqa: E402
        if entry.get("type") == "ap":
            want = omada_ap_model.compile_desired(
                entry, {**networks, "guests": {"vlan": 50}},
                {}, {"bands": ["2.4", "5"], "wpa3": True})
            check(want["ssids"], f"example {name} compiled to {want}")
            continue
        want = omada_model.compile_desired(entry, networks)
        check(want["management"] and want["ports"], f"example {name} compiled to {want}")
        continue
    if entry.get("kind") == "ruckus":
        sys.path.insert(0, str(ROOT / "ansible/roles/network-ruckus/files"))
        import ruckus_model  # noqa: E402
        want = ruckus_model.compile_desired(entry, {**networks, "guests": {"vlan": 50}}, {})
        check(want and want["Home"]["vlan"] == 20 and want["Guests"]["encryption"] == "wpa2",
              f"example {name} compiled to {want}")
        continue
    sections = routeros_model.compile_sections(entry, networks)
    check({s["name"] for s in sections} >= {"identity", "ports", "vlans", "management_routes"},
          f"example {name} compiled to {[s['name'] for s in sections]}")

# The shared playbook reaches a kind only through its role's hook files.
playbook = (ROOT / "ansible/playbooks/network/devices.yml").read_text()
check("mikrotik" not in playbook.lower(), "the shared network playbook names a device kind")
for hook in ("access", "reconcile", "bootstrap"):
    check((ROOT / f"ansible/roles/network-mikrotik/tasks/{hook}.yml").is_file(),
          f"network-mikrotik has no {hook} hook")

# The shared playbook, run as a job would: each device on its own, unmanaged ones skipped,
# a failure collected while the rest continue, and no secret in the log.
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
lab = Lab()
broken = copy.deepcopy(DEVICE)
broken["ports"]["ether2"] = {"pvid": 20}
play = yaml.safe_load((ROOT / "ansible/playbooks/network/devices.yml").read_text())
play[0].pop("pre_tasks")
login = {"username": "homelab-infra", "ssh_private_key": SECRET_KEY + "\n",
         "ssh_public_key": "ssh-rsa AAAAfakepublic", "backup_password": BACKUP_PASSWORD}
play[0]["vars"] = {
    "homelabinfra_config": {"networks": NETWORKS, "infrastructure": {"network_devices": {
        "broken-1": broken, "access-1": DEVICE,
        "unmanaged-1": {"kind": "mikrotik", "address": "192.0.2.9"}}}},
    "homelabinfra_infra": {"firewall": {"provider": "none"}},
    "homelabinfra_vault": {"network-devices": {"access-1": login, "broken-1": login}},
    "network_device_ssh": str(FAKE),
}
playbook = ROOT / f"ansible/playbooks/network/.gate-{os.getpid()}.yml"
try:
    playbook.write_text(yaml.safe_dump(play))
    proc = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(playbook)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
             "FAKE_ROUTEROS_STATE": str(lab.state_file), "LAB_STATE_DIR": str(lab.state_dir)})
finally:
    playbook.unlink(missing_ok=True)
output = proc.stdout + proc.stderr
check(proc.returncode != 0 and "broken-1:" in output and "VLAN IDs come from networks" in output,
      f"playbook did not report the broken device:\n{output[-3000:]}")
check("ports ether2: set pvid 1 -> 20" in output, f"playbook did not check access-1:\n{output[-3000:]}")
check("unmanaged-1 is not managed" in output, "playbook did not report the unmanaged device")
check("192.0.2.9" not in json.dumps(lab.state()["log"]), "the unmanaged device was contacted")
check(not changes_in(lab.statements()), "check mode changed the switch through the playbook")
for secret in (BACKUP_PASSWORD, "fake-private-key-material"):
    check(secret not in output, "a login secret reached the playbook output")

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("network devices: ok")
