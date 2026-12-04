#!/usr/bin/env python3
"""Guard Uptime Kuma's native method: exact pins, the rendered unit, the playbook wiring."""

import subprocess
import tempfile
from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/uptime-kuma"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/uptime-kuma.yml").read_text())["uptime_kuma_defaults"]

# One exact upstream release for both methods; Node comes from a pinned runtime.
app = defaults["app"]
assert app["image_tag"] == app["native_version"] and app["image_tag"].count(".") == 2, app
install = (role / "tasks/native-install.yml").read_text()
assert "https://github.com/louislam/uptime-kuma.git" in install and "argv: [npm, run, setup]" in install
assert "native_version" in install and "node_version" in install

# Deploy is a shim on playbooks/apps/deploy.yml, which provisions the native guest and gives
# it the same OS baseline as a Docker stack host.
playbook = yaml.safe_load((repo / "ansible/playbooks/apps/uptime-kuma.yml").read_text())
assert playbook[0]["ansible.builtin.import_playbook"] == "deploy.yml"

# Creating the data directory before Git clone must leave the clone directory empty.
role_defaults = yaml.safe_load((role / "defaults/main.yml").read_text())
source = Path(role_defaults["uptime_kuma_native_dir"])
data = Path(app["data_path"].replace("{{ instance }}", "uptime-kuma"))
assert source != data and source not in data.parents, (source, data)

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    variables = {"instance": "uptime-kuma", "uptime_kuma_service": "uptime-kuma",
                 "uptime_kuma_native_dir": str(source), "uptime_kuma_node_dir": "/opt/node-v24-linux-x64",
                 "homelabinfra_config": {"timezone": "UTC"},
                 "app_config": {"app": {**app, "data_path": "/opt/uptime-kuma/data"}}}
    play = root / "render.yml"
    play.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "vars": variables, "tasks": [
        {"ansible.builtin.template": {"src": str(role / "templates/native.service.j2"), "dest": str(root / "unit")}}]}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(play)],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    unit = (root / "unit").read_text()
assert "ExecStart=/opt/node-v24-linux-x64/bin/node /opt/uptime-kuma/source/server/server.js" in unit
for expected in ('Environment="DATA_DIR=/opt/uptime-kuma/data/"', f'Environment="UPTIME_KUMA_PORT={app["port"]}"',
                 "User=uptime-kuma"):
    assert expected in unit, expected

# Backup and restore go through the shared operations with the method's runtime.
backup = yaml.safe_load((role / "tasks/backup.yml").read_text())
upload = next(t for t in backup if "pbs-client-backup.yml" in str(t.get("ansible.builtin.include_tasks", "")))
assert "uptime_kuma_native" in upload["vars"]["pbs_client_runtime"]
guest = (role / "tasks/restore-guest.yml").read_text()
assert "_kuma_restore_runtime" in guest
assert "'native'" in (role / "tasks/restore.yml").read_text()

print("uptime-kuma native pins one release, renders its unit and uses the shared backup and restore")
