#!/usr/bin/env python3
"""Guard Homepage's native method: exact pins and the rendered unit."""

import subprocess
import tempfile
from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/homepage"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/homepage.yml").read_text())["homepage_defaults"]

app = defaults["app"]
assert app["image"].endswith(f":v{app['native_version']}"), app
for key in ("native_node_sha256", "native_pnpm_sha256"):
    assert len(app[key]) == 64, key
install = (role / "tasks/native.yml").read_text()
assert "git" in install and "--frozen-lockfile" in install and "native_pnpm_sha256" in install

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    variables = {"instance": "homepage", "homepage_native_root": "/opt/homepage", "homepage_native_config": "/etc/homepage",
                 "homepage_native_user": "homepage", "homepage_fqdn": "homepage.example.test",
                 "homelabinfra_config": {"timezone": "UTC"}, "app_config": {"app": app}}
    play = root / "render.yml"
    play.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "vars": variables, "tasks": [
        {"ansible.builtin.template": {"src": str(role / "templates/native.service.j2"), "dest": str(root / "unit")}}]}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(play)],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    unit = (root / "unit").read_text()
for expected in ("next start -H 0.0.0.0 -p 3000", "HOMEPAGE_ALLOWED_HOSTS=homepage.example.test",
                 "HOMEPAGE_CONFIG_DIR=/etc/homepage", "User=homepage"):
    assert expected in unit, expected
print("homepage native: ok")
