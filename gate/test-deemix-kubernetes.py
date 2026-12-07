#!/usr/bin/env python3
"""Run Deemix's Kubernetes settings edit against an existing JSON file.

It preserves unrelated values, types and ownership and reports no change on a repeat.
The config and dispatch checks are in gate/proofs/deemix/test-deemix-kubernetes-config.py.

Guards against: a Deemix settings edit that changes unrelated values or reports change on a repeat.
"""

from pathlib import Path
import json
import subprocess
import tempfile

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as REPO  # noqa: E402


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text())


def main():
    # Exercise the in-container JSON edit: preserve canaries, types and ownership,
    # and report no change on its first repeat.
    settings = read_yaml("ansible/roles/deemix/tasks/kubernetes-settings.yml")[0]
    argv = settings["ansible.builtin.command"]["argv"]
    assert argv[-3:-1] == ["sh", "-ec"]
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "config.json"
        original = {"createSingleFolder": False, "tracknameTemplate": "canary", "number": 7}
        config.write_text(json.dumps(original))
        owner = config.stat().st_uid
        script = argv[-1].replace("/config/", directory + "/")
        for expected in ("changed", "unchanged"):
            result = subprocess.run(["sh", "-ec", script], check=True, capture_output=True, text=True)
            assert result.stdout.strip() == expected
            assert json.loads(config.read_text()) == {**original, "createSingleFolder": True}
            assert config.stat().st_uid == owner
        assert sorted(p.name for p in Path(directory).iterdir()) == ["config.json"]


if __name__ == "__main__":
    main()
