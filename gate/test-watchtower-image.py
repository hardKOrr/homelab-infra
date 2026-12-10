#!/usr/bin/env python3
"""Render configure-watchtower.yml's Compose file for configured and default images.

Runs the task's real image-resolve step, then writes the task's own Compose template
to a temp file. Checks: config's image and tag win; absent config gives the defaults
from vars/homelabinfra-defaults.yml (the maintained fork); the opt-in label variable stays.

Guards against: the Compose file ignoring a configured Watchtower image or the default.
"""
import os, subprocess, tempfile
from pathlib import Path
import yaml

R = Path(__file__).resolve().parent.parent
TASKS = R / "ansible/tasks/bootstrap/configure-watchtower.yml"
DEFAULTS = yaml.safe_load((R / "ansible/vars/homelabinfra-defaults.yml").read_text())
tasks = yaml.safe_load(TASKS.read_text())
resolve = next(t for t in tasks if t["name"].endswith("Resolve image and tag from config"))
write = next(t for t in tasks if t["name"].endswith("Write docker-compose.yml"))["ansible.builtin.copy"]["content"]

CASES = {
    "default": ({}, DEFAULTS["homelabinfra_defaults"]["infrastructure"]["watchtower"]["image"]),
    "full-reference": ({"infrastructure": {"watchtower": {"image": "registry.example:5000/wt:latest"}}},
                       "registry.example:5000/wt:latest"),
    "configured": ({"infrastructure": {"watchtower": {"image": "registry.example/wt", "tag": "9.9"}}},
                   "registry.example/wt:9.9"),
    "tag-only": ({"infrastructure": {"watchtower": {"tag": "edge"}}},
                 "ghcr.io/nicholas-fedor/watchtower:edge"),
}
with tempfile.TemporaryDirectory() as t:
    for case, (cfg, expected) in CASES.items():
        out = Path(t) / f"{case}.compose"
        play = [{"hosts": "localhost", "gather_facts": False,
                 "vars": {"homelabinfra_defaults": DEFAULTS["homelabinfra_defaults"], "homelabinfra_config": cfg},
                 "tasks": [resolve,
                           {"ansible.builtin.copy": {"dest": str(out), "content": write}}]}]
        path = Path(t) / f"{case}.yml"
        path.write_text(yaml.safe_dump(play))
        p = subprocess.run([os.environ.get("GATE_ANSIBLE_PLAYBOOK", "ansible-playbook"), "-i", "localhost,", "-c", "local", str(path)],
                           capture_output=True, text=True, cwd=R / "ansible")
        assert p.returncode == 0, f"{case}\n{p.stdout}\n{p.stderr}"
        text = out.read_text()
        assert yaml.safe_load(text)["services"]["watchtower"]["image"] == expected, f"{case}\n{text}"
        assert "containrrr" not in text and 'WATCHTOWER_LABEL_ENABLE: "true"' in text, f"{case}\n{text}"
print("watchtower image: ok")
