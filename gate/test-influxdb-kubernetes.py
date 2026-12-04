#!/usr/bin/env python3
"""Run database-client.sh against influx and curl shims: a failed backup leaves no archive and a failed restore returns an error.

The static assertions are in gate/proofs/influxdb/test-influxdb-kubernetes-config.py."""

import os
from pathlib import Path
import subprocess
import tempfile

from jinja2 import Environment, StrictUndefined
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/influxdb"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))


script = ROOT / "ansible/tasks/database/scripts/database-client.sh"

# ── The client drives influx and fails when it fails ───────────────────────────────────
with tempfile.TemporaryDirectory(prefix="influxdb-client-") as tmp:
    bin_dir = Path(tmp)
    (bin_dir / "influx").write_text(
        '#!/bin/sh\necho "$*" >> "$CALLS"\n'
        '[ "$1" = "$FAIL_ON" ] && exit 1\n'
        'if [ "$1" = backup ]; then echo m > "$2/1.manifest"; fi\nexit 0\n')
    (bin_dir / "curl").write_text(
        '#!/bin/sh\nprintf \'{"buckets":[{"orgID":"a"},{"orgID":"a"}]}\'\n')
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    calls = bin_dir / "calls"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DB_ENGINE": "influxdb",
           "DB_HOST": "tsdb", "DB_PORT": "8086", "DB_USER": "operator", "DB_PASSWORD": "tok", "CALLS": str(calls)}

    def run(action, fail_on="NONE", *args):
        return subprocess.run(["sh", str(script), action, *args], env={**env, "FAIL_ON": fail_on},
                              capture_output=True, text=True, timeout=120)

    point = bin_dir / "influxdb.tar"
    assert run("server-dump", "NONE", str(point)).returncode == 0 and point.stat().st_size > 0
    assert run("server-dump", "backup", str(bin_dir / "bad.tar")).returncode != 0
    assert not (bin_dir / "bad.tar").exists()
    assert run("server-verify", "NONE", str(point)).returncode == 0
    (bin_dir / "empty.tar").write_bytes(b"")
    assert run("server-verify", "NONE", str(bin_dir / "empty.tar")).returncode != 0
    calls.write_text("")
    assert run("server-load", "NONE", str(point)).returncode == 0
    restore_call = calls.read_text().strip()
    assert restore_call.startswith("restore ") and "--full" in restore_call and "--token tok" in restore_call
    assert run("server-load", "restore", str(point)).returncode != 0
    assert run("server-inspect").stdout.strip() == "2 buckets"

print('influxdb-kubernetes behavior checks passed')
