#!/usr/bin/env python3
"""Run Vaultwarden Cutover's seed import against a fake Bitwarden CLI.

Guards against: Cutover overwriting a stored secret from the operator's seed file, keeping
the seed file after a failed import, printing a seed value, or dropping an entry that
config does not use yet.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

import sys; from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

repo = ROOT
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
TASK = repo / "ansible/tasks/bitwarden/import-seed.yml"
SECRETS = {
    "key": "fixture-seed-ssh-private-Zx9",
    "backup": "fixture-seed-backup-Qw7",
    "admin": "fixture-seed-admin-Kp3",
    "fw_key": "fixture-seed-fw-key-Lm2",
    "fw_secret": "fixture-seed-fw-secret-Nb8",
    "stored": "fixture-stored-other-Vc5",
    "ap_login": "fixture-seed-ap-login-Hd4",
    "ssid": "fixture-seed-ssid-pass-Rt6",
}
failures = []

FAKE_BW = """#!/usr/bin/env python3
import base64, json, os, sys
from pathlib import Path

args = sys.argv[1:]
path = Path(os.environ['FAKE_BW_STATE'])
state = json.loads(path.read_text())

def save():
    path.write_text(json.dumps(state))

if args == ['status']:
    print(json.dumps({'status': 'unlocked', 'userEmail': 'automation@example.com'}))
elif args[:2] == ['list', 'organizations']:
    print(json.dumps([{'id': 'org-id', 'name': 'homelab-infra'}]))
elif args[:2] == ['list', 'org-collections']:
    print(json.dumps([{'id': 'collection-id', 'name': 'platform-secrets'}]))
elif args[:2] == ['list', 'org-members']:
    print(json.dumps([{'id': 'automation', 'email': 'automation@example.com', 'type': 1}]))
elif args[:2] == ['list', 'items']:
    term = args[3] if len(args) > 3 else ''
    print(json.dumps([i for i in state['items'] if term in i['name']]))
elif args[:2] == ['get', 'item']:
    item = next((i for i in state['items'] if i['id'] == args[2]), None)
    if item is None:
        sys.exit(1)
    print(json.dumps(item))
elif args == ['encode']:
    print(base64.b64encode(sys.stdin.buffer.read()).decode())
elif args[:2] == ['edit', 'item']:
    value = json.loads(base64.b64decode(args[3]))
    value['id'] = args[2]
    state['items'] = [value if i['id'] == args[2] else i for i in state['items']]
    state['writes'].append(value['name'])
    save()
    print(json.dumps(value))
elif args[:2] == ['create', 'item']:
    value = json.loads(base64.b64decode(args[2]))
    value['id'] = 'item-%d' % len(state['items'])
    state['items'].append(value)
    state['writes'].append(value['name'])
    save()
    print(json.dumps(value))
elif args == ['sync']:
    print('{}')
else:
    print('unsupported fake bw command', file=sys.stderr)
    sys.exit(2)
"""


def item(name, fields):
    return {
        "id": "stored-" + name.rsplit("/", 1)[-1], "name": name, "type": 2,
        "organizationId": "org-id", "collectionIds": ["collection-id"],
        "secureNote": {"type": 0},
        "fields": [{"name": k, "value": v, "type": 1} for k, v in fields.items()],
    }


def seed():
    return {
        "network-devices": {"core-switch": {
            "username": "homelab-infra", "ssh_private_key": SECRETS["key"],
            "backup_password": SECRETS["backup"]}},
        "firewall-admin": {"api_key": SECRETS["fw_key"], "api_secret": SECRETS["fw_secret"]},
        "apps": {"grafana": {"admin_password": SECRETS["admin"]},
                 "ghost": {"admin_password": SECRETS["admin"]}},
    }


def run(case, items, seed_data, *, infra=None):
    """Run the task file once; return (result, state, seed file path)."""
    directory = Path(tempfile.mkdtemp(prefix=f"seed-{case}-"))
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    (bin_dir / "bw").write_text(FAKE_BW)
    (bin_dir / "bw").chmod(0o755)
    state_path = directory / "bw-state.json"
    state_path.write_text(json.dumps({"items": items, "writes": []}))
    seed_path = directory / "seed.json"
    seed_path.write_text(json.dumps(seed_data))
    seed_path.chmod(0o600)
    apps = directory / "apps"
    apps.mkdir()
    (apps / "grafana.yml").write_text("app: {}\n")
    play = [{
        "name": "Seed import fixture",
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {
            "homelabinfra_config": {"infrastructure": infra if infra is not None else {
                "network_devices": {"core-switch": {"kind": "mikrotik", "managed": True}},
                "firewall": {"provider": "opnsense"}}},
            "seed_import_file": str(seed_path),
            "load_config_config_dir": str(directory),
            "load_config_defaults_dir": str(repo / "ansible/vars"),
        },
        "tasks": [{"ansible.builtin.include_tasks": str(TASK)}],
    }]
    play_path = directory / "play.yml"
    play_path.write_text(yaml.safe_dump(play))
    env = os.environ.copy()
    env.update({
        "ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg"),
        "ANSIBLE_NOCOLOR": "1",
        "BW_SESSION": "fixture-session",
        "BITWARDENCLI_APPDATA_DIR": str(directory),
        "FAKE_BW_STATE": str(state_path),
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
    })
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(play_path)],
                            capture_output=True, text=True, check=False, env=env)
    # The callback wraps long messages, so checks match on collapsed whitespace.
    result.text = " ".join((result.stdout + result.stderr).split())
    return result, json.loads(state_path.read_text()), seed_path


def fields_of(state, name):
    match = [i for i in state["items"] if i["name"] == name]
    return {f["name"]: f["value"] for f in match[0]["fields"]} if match else None


def check(label, condition, result=None):
    if condition:
        print(f"  ok  {label}")
        return
    failures.append(label)
    print(f"FAIL {label}")
    if result is not None:
        print("\n".join((result.stdout + result.stderr).splitlines()[-30:]))


def no_secret_printed(label, result):
    output = result.stdout + result.stderr
    check(f"{label}: no seed value is printed",
          not any(value in output for value in SECRETS.values()), result)


def main():
    if not ansible.exists():
        print(f"seed-import test: {ansible} is missing", file=sys.stderr)
        return 1

    # A new item, an item already matching, and a stored field the seed leaves alone.
    stored = [item("homelab-infra/apps/grafana",
                   {"admin_password": SECRETS["admin"], "api_token": SECRETS["stored"]})]
    result, state, seed_path = run("new", stored, seed())
    check("new and matching items: the import succeeds", result.returncode == 0, result)
    check("new item: network-devices/core-switch is created with its fields",
          fields_of(state, "homelab-infra/network-devices/core-switch") == {
              "username": "homelab-infra", "ssh_private_key": SECRETS["key"],
              "backup_password": SECRETS["backup"]}, result)
    check("new item: firewall-admin is created",
          fields_of(state, "homelab-infra/firewall-admin") == {
              "api_key": SECRETS["fw_key"], "api_secret": SECRETS["fw_secret"]}, result)
    check("matching item: apps/grafana is not rewritten",
          "homelab-infra/apps/grafana" not in state["writes"], result)
    check("matching item: apps/grafana keeps its other stored field",
          fields_of(state, "homelab-infra/apps/grafana")["api_token"] == SECRETS["stored"])
    check("an app with no config/apps file is still imported",
          fields_of(state, "homelab-infra/apps/ghost") == {"admin_password": SECRETS["admin"]})
    check("an entry config does not use is reported as unused",
          "apps.ghost (no config/apps/ghost.yml)" in result.text, result)
    check("a used entry is not reported as unused",
          "network-devices.core-switch (" not in result.text, result)
    check("the seed file is deleted after every readback", not seed_path.exists())
    no_secret_printed("new and matching items", result)

    # An access point's login and SSID passphrases (ssid/<SSID name>) are imported as fields.
    ap_seed = {"network-devices": {"ap": {"username": "admin", "password": SECRETS["ap_login"],
                                          "ssid/Home Wi-Fi": SECRETS["ssid"]}}}
    result, state_ap, _ = run("ap", [], ap_seed)
    check("access point: the import succeeds", result.returncode == 0, result)
    check("access point: its login and passphrase fields are stored",
          fields_of(state_ap, "homelab-infra/network-devices/ap") == {
              "username": "admin", "password": SECRETS["ap_login"],
              "ssid/Home Wi-Fi": SECRETS["ssid"]}, result)
    no_secret_printed("access point", result)

    # A rerun on a vault that now holds every seed value writes nothing.
    result, state2, _ = run("rerun", state["items"], seed())
    check("rerun: the import succeeds", result.returncode == 0, result)
    check("rerun: no item is written", state2["writes"] == [], result)

    # A conflicting stored value stops the import before any write and keeps the seed.
    stored = [item("homelab-infra/firewall-admin", {"api_key": SECRETS["stored"]})]
    result, state, seed_path = run("conflict", stored, seed())
    check("conflicting item: the import fails", result.returncode != 0, result)
    check("conflicting item: the item and field are named",
          "homelab-infra/firewall-admin field api_key" in result.text, result)
    check("conflicting item: nothing is written", state["writes"] == [], result)
    check("conflicting item: the seed file is kept", seed_path.exists())
    no_secret_printed("conflicting item", result)

    # Unknown keys stop the import and name only the key path.
    bad = seed()
    bad["apps"]["grafana"]["password"] = SECRETS["stored"]
    bad["mystery"] = {"x": SECRETS["stored"]}
    result, state, seed_path = run("shape", [], bad)
    check("malformed seed: the import fails", result.returncode != 0, result)
    check("malformed seed: each bad key path is named",
          "apps.grafana.password is not a field" in result.text
          and "mystery is not a seed key" in result.text, result)
    check("malformed seed: nothing is written", state["writes"] == [])
    no_secret_printed("malformed seed", result)

    # firewall entries are unused without firewall.provider: opnsense.
    result, _, _ = run("unused", [], {"firewall-admin": seed()["firewall-admin"]}, infra={})
    check("firewall-admin without an OPNsense firewall is imported and reported unused",
          result.returncode == 0
          and "firewall-admin (firewall.provider is not opnsense)" in result.text, result)

    if failures:
        print(f"seed-import test: {len(failures)} failure(s)")
        return 1
    print("seed-import test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
