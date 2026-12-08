#!/usr/bin/env python3
"""Run bootstrap-rundeck.sh's seed install and Vault-mode phase with the container stubbed.

Guards against: a Vault-mode runner refusing a supplied seed file, the seed file being
installed with the wrong mode or owner, Bootstrap Platform running before Import Seed
Secrets, the root cleanup deleting a seed.json that was never imported, and the script
going on to Bootstrap Platform without a Rundeck API token or after the import failed.
"""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

SCRIPT = ROOT / "rundeck/bootstrap-rundeck.sh"
failures = []

HARNESS = r'''
set -euo pipefail
die()  { printf 'DIE %s\n' "$*"; exit 1; }
info() { printf 'INFO %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; }
log()  { printf 'LOG %s\n' "$*"; }
in_ct() { "$@"; }
ct_file_exists() { test -e "$1"; }
push_file() { mkdir -p "$(dirname "$2")"; cp "$1" "$2"; chmod "$3" "$2"; }
# The stub run records the seed file's mode at the moment the job starts, and imports it
# (deletes it) the way the real job does on success.
rd_run_job() {
  printf 'RUN %s %s\n' "$1" "$(stat -c %a "$LAB_SEED_JSON" 2>/dev/null || echo absent)" >> "$RUNLOG"
  if [ "$1" = "Import Seed Secrets" ]; then
    [ "${FAIL_IMPORT:-0}" = 1 ] && return 1
    rm -f "$LAB_SEED_JSON"
  fi
  return 0
}
'''


def script_parts():
    text = SCRIPT.read_text()
    install = re.search(r"^install_seed_file\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    start = text.index("\nVAULT_MODE=0\n")
    vault = text[start:text.index("# ── Summary", start)]
    return install, vault


def run(case, *, supplied=False, on_runner=False, token="fixture-token", fail_import=False):
    root = Path(tempfile.mkdtemp(prefix=f"vault-seed-{case}-"))
    etc = root / "etc"
    (etc / "state").mkdir(parents=True)
    (etc / "secrets.d").mkdir()
    for marker in ("vault-mode", "cutover-complete"):
        (etc / "state" / marker).write_text("version=1\n")
    (etc / "secrets.d/dns.env").write_text("leftover\n")
    seed_json = etc / "secrets.d/seed.json"
    if on_runner:
        seed_json.write_text("{}\n")
        seed_json.chmod(0o600)
    config = root / "config"
    if supplied:
        (config / "seed").mkdir(parents=True)
        (config / "seed/secrets.json").write_text("{}\n")
        (config / "seed/secrets.json").chmod(0o600)
    bin_dir = root / "bin"
    bin_dir.mkdir()
    (bin_dir / "chown").write_text('#!/bin/sh\nprintf "CHOWN %s\\n" "$*" >> "$CHOWNLOG"\n')
    (bin_dir / "chown").chmod(0o755)
    cred = root / "cred"
    cred.write_text("VAULTWARDEN_AUTOMATION_PASSWORD=x\n")
    install, vault = script_parts()
    env = os.environ.copy()
    env.update({
        "PATH": f"{bin_dir}:{env['PATH']}",
        "RUNLOG": str(root / "runs"), "CHOWNLOG": str(root / "chowns"),
        "LAB_ETC": str(etc), "LAB_SEED_JSON": str(seed_json),
        "LAB_SSH_KEY": str(etc / "secrets.d/id_ed25519"), "CRED_FILE": str(cred),
        "SEED_FILE": str(config / "seed/secrets.json") if supplied else "",
        "DEPLOY_VAULTWARDEN": "1", "RD_TOKEN": token, "RD_URL": "https://rundeck.example.test",
        "FAIL_IMPORT": "1" if fail_import else "0",
    })
    result = subprocess.run(["bash", "-c", HARNESS + install + "install_seed_file\n" + vault],
                            capture_output=True, text=True, env=env)
    runs = (root / "runs").read_text().splitlines() if (root / "runs").exists() else []
    chowns = (root / "chowns").read_text() if (root / "chowns").exists() else ""
    return result, runs, chowns, seed_json, etc


def check(label, condition, detail=""):
    if condition:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL {label}" + (f"\n{detail}" if detail else ""))


def main():
    result, runs, chowns, seed_json, etc = run("supplied", supplied=True)
    out = result.stdout + result.stderr
    check("supplied seed in Vault mode: the script goes on", result.returncode == 0, out)
    check("supplied seed: installed as secrets.d/seed.json, mode 0600, for the job user",
          f"CHOWN rundeck:rundeck {seed_json}" in chowns
          and runs[:1] == ["RUN Import Seed Secrets 600"], f"{runs}\n{chowns}\n{out}")
    check("supplied seed: Import Seed Secrets runs before Bootstrap Platform",
          runs == ["RUN Import Seed Secrets 600", "RUN Bootstrap Platform absent"], runs)
    check("supplied seed: other leftover seed files are still removed as root",
          not (etc / "secrets.d/dns.env").exists(), out)

    result, runs, _, seed_json, _ = run("on-runner", on_runner=True)
    out = result.stdout + result.stderr
    check("seed already on the runner: it is imported, not removed",
          result.returncode == 0 and runs[:1] == ["RUN Import Seed Secrets 600"]
          and f"removed leftover seed file {seed_json}" not in out, f"{runs}\n{out}")
    check("seed already on the runner: Bootstrap Platform runs after the import",
          runs == ["RUN Import Seed Secrets 600", "RUN Bootstrap Platform absent"], runs)

    result, runs, _, seed_json, _ = run("no-token", on_runner=True, token="")
    out = result.stdout + result.stderr
    check("no API token: the script stops and names secrets.d/seed.json",
          result.returncode != 0 and f"DIE {seed_json} is on the runner" in out, out)
    check("no API token: nothing runs and the seed file is kept",
          runs == [] and seed_json.exists(), runs)

    result, runs, _, seed_json, _ = run("import-fails", supplied=True, fail_import=True)
    out = result.stdout + result.stderr
    check("failed import: the script stops and names Import Seed Secrets",
          result.returncode != 0 and "DIE Import Seed Secrets failed" in out, out)
    check("failed import: Bootstrap Platform does not run",
          runs == ["RUN Import Seed Secrets 600"], runs)

    result, runs, _, _, _ = run("no-seed")
    check("no seed anywhere: only Bootstrap Platform runs",
          result.returncode == 0 and runs == ["RUN Bootstrap Platform absent"],
          f"{runs}\n{result.stdout}{result.stderr}")

    if failures:
        print(f"bootstrap vault seed test: {len(failures)} failure(s)")
        return 1
    print("bootstrap vault seed test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
