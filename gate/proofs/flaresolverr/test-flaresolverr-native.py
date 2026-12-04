#!/usr/bin/env python3
"""Guard FlareSolverr's native method: exact pins and the rendered unit."""

import subprocess
import tempfile
from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/flaresolverr"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/flaresolverr.yml").read_text())["flaresolverr_defaults"]

# One exact upstream release for every method.
app = defaults["app"]
assert app["image"] == f"flaresolverr/flaresolverr:v{app['native_version']}", app
assert app["native_version"].count(".") == 2 and len(app["native_sha256"]) == 64
install = (role / "tasks/native.yml").read_text()
assert "flaresolverr_linux_x64.tar.gz" in install and "native_sha256" in install

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    variables = {"instance": "flaresolverr", "flaresolverr_service": "flaresolverr",
                 "flaresolverr_native_dir": "/opt/flaresolverr-3.5.2", "flaresolverr_home": "/var/lib/flaresolverr",
                 "homelabinfra_config": {"timezone": "UTC"}, "app_config": {"app": app}}
    play = root / "render.yml"
    play.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "vars": variables, "tasks": [
        {"ansible.builtin.template": {"src": str(role / "templates/native.service.j2"), "dest": str(root / "unit")}}]}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(play)],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    unit = (root / "unit").read_text()
assert "ExecStart=/opt/flaresolverr-3.5.2/flaresolverr/flaresolverr" in unit
for expected in (f'Environment="PORT={app["port"]}"', f'Environment="LOG_LEVEL={app["log_level"]}"', "User=flaresolverr"):
    assert expected in unit, expected
print("flaresolverr native: ok")
