#!/usr/bin/env python3
"""Guard Jellyseerr's native method: exact pins and the rendered unit."""

import subprocess
import tempfile
from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/jellyseerr"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/jellyseerr.yml").read_text())["jellyseerr_defaults"]

app = defaults["app"]
assert app["image"].endswith(f"/seerr-team/seerr:v{app['native_version']}"), app
for key in ("native_node_sha256", "native_pnpm_sha256"):
    assert len(app[key]) == 64, key
install = (role / "tasks/native.yml").read_text()
assert "-linux-x64/bin:/usr/local/bin" in install, "the build PATH must reach the pinned Node's npx"
assert "seerr-team/seerr.git" in install and "--frozen-lockfile" in install and "native_pnpm_sha256" in install

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    variables = {"instance": "jellyseerr", "jellyseerr_native_root": "/opt/jellyseerr/src",
                 "jellyseerr_native_user": "jellyseerr", "homelabinfra_config": {"timezone": "UTC"},
                 "app_config": {"app": app}}
    play = root / "render.yml"
    play.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "vars": variables, "tasks": [
        {"ansible.builtin.template": {"src": str(role / "templates/native.service.j2"), "dest": str(root / "unit")}}]}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(play)],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    unit = (root / "unit").read_text()
for expected in ("ExecStart=/usr/local/bin/node dist/index.js", "CONFIG_DIRECTORY=/opt/jellyseerr/config",
                 "PORT=5055", "User=jellyseerr", "WorkingDirectory=/opt/jellyseerr/src"):
    assert expected in unit, expected
print("jellyseerr native: ok")
