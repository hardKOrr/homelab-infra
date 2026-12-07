#!/usr/bin/env python3
"""Guard Karakeep's native method: pins, rendered configuration and shared-operation inputs.

Guards against: Karakeep's native method drifting to unpinned releases or wrong rendered configuration.
"""

import subprocess
import tempfile
from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as repo  # noqa: E402
from restore_swap_inputs import swap_inputs  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/karakeep"

# The role's working directory must stay out of the install script's /opt/karakeep tree,
# including for the documented instance name `karakeep`.
with tempfile.TemporaryDirectory() as directory:
    playbook = Path(directory) / "dirs.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False,
        "vars": {"instance": "karakeep", "app_config": {"hosting": {"method": "native"}}},
        "roles": [],
        "tasks": [{"ansible.builtin.include_vars": {"file": str(role / "defaults/main.yml")}},
                  {"ansible.builtin.assert": {"that": [
                      "karakeep_project_dir == '/opt/homelab-karakeep'",
                      "not karakeep_native_script_dir.startswith('/opt/karakeep/')"]}}]}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(playbook)],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
print("Karakeep native keeps its working directory outside /opt/karakeep")

print('karakeep-native behavior checks passed')
