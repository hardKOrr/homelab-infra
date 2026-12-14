#!/usr/bin/env python3
"""Prove an app redeploy keeps ntfy.env while an old lab-maintenance-reboot still sources it."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT
import yaml

tasks = yaml.safe_load((ROOT / "ansible/tasks/bootstrap/configure-unattended-upgrades.yml").read_text())
names = ["Check whether the installed maintenance script still reads the old credential file",
         "Remove the previous per-provider credential file once nothing reads it"]
chosen = [next(t for t in tasks if t.get("name") == name) for name in names]
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"

for label, script, kept in (("old script", ". /etc/homelab-infra/ntfy.env\n", True),
                            ("migrated script", "/usr/local/sbin/lab-notify\n", False),
                            ("no timer installed", None, False)):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env_file, timer = root / "ntfy.env", root / "lab-maintenance-reboot"
        env_file.write_text("NTFY_URL=x\n")
        if script is not None:
            timer.write_text(script)
        text = yaml.safe_dump(chosen).replace("/etc/homelab-infra/ntfy.env", str(env_file)) \
            .replace("/usr/local/sbin/lab-maintenance-reboot", str(timer))
        # The grep pattern is rewritten to the temp path too, so an "old" script is one
        # that sources that path.
        play = [{"hosts": "localhost", "gather_facts": False,
                 "vars": {"_guest_notifications_enabled": True},
                 "tasks": yaml.safe_load(text)}]
        (root / "play.yml").write_text(yaml.safe_dump(play))
        if script is not None and kept:
            timer.write_text(f". {env_file}\n")
        result = subprocess.run([str(ANSIBLE), "-i", "localhost,", "-c", "local", str(root / "play.yml")],
                                capture_output=True, text=True,
                                env=dict(os.environ, ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg")))
        assert result.returncode == 0, result.stdout + result.stderr
        assert env_file.exists() == kept, (label, result.stdout)
print("legacy maintenance timer keeps its credential file until migrated")
