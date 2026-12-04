#!/usr/bin/env python3
"""Guard Open WebUI's native method: the pinned PyPI package and the shared-operation inputs."""

from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
role = repo / "ansible/roles/open-webui"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/open-webui.yml").read_text())["open_webui_defaults"]

assert defaults["hosting"]["method"] == "docker"
version = defaults["app"]["native_version"]
assert defaults["app"]["image"].endswith(f":v{version}")

native = (role / "tasks/native.yml").read_text()
assert 'open-webui=={{ app_config.app.native_version }}' in native

# The package is installed as root but runs unprivileged: every directory the unit points
# upstream at for writing must be created owned by the service user.
unit = (role / "templates/open-webui.service.j2").read_text()
assert "Environment=STATIC_DIR={{ open_webui_native_static }}" in unit
assert "Environment=DATA_DIR={{ app_config.app.data_path }}" in unit
static = next(t for t in yaml.safe_load(native) if t["name"].endswith("service-owned static directory"))
assert static["ansible.builtin.file"]["path"] == "{{ open_webui_native_static }}"
assert static["ansible.builtin.file"]["owner"] == "{{ open_webui_native_user }}"

main = (role / "tasks/main.yml").read_text()
assert 'pbs_client_runtime: "{{ open_webui_runtime }}"' in main
restore = (role / "tasks/restore-docker.yml").read_text()
assert 'recovery_swap_runtime: "{{ open_webui_runtime }}"' in restore
assert "OPEN_WEBUI_RUNTIME" in (role / "templates/open-webui-recovery.env.j2").read_text()

print("Open WebUI native pins the PyPI package and reuses the shared backup and restore")
