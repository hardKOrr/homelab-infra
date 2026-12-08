#!/usr/bin/env python3
"""Run Import Seed Secrets (playbooks/maintenance/import-seed-secrets.yml) against a fake
Bitwarden CLI.

Guards against: the job reading a seed file before Vaultwarden Cutover has finished, a
missing seed file failing the job or changing anything, a new item not landing, a matching
item being rewritten, a conflicting value being overwritten, and a conflict message that
sends the operator to Vaultwarden Cutover instead of Import Seed Secrets.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

PLAYBOOK = ROOT / "ansible/playbooks/maintenance/import-seed-secrets.yml"
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
# The fake bw and the item shape are the Cutover seed-import proof's own.
_spec = importlib.util.spec_from_file_location(
    "seed_import_proof", ROOT / "gate/proofs/bootstrap-config-dir/test-seed-import.py")
_proof = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_proof)
FAKE_BW, item = _proof.FAKE_BW, _proof.item

NEW = "fixture-import-seed-new-Tq6"
OTHER = "fixture-import-seed-other-Wd3"
ITEM = "homelab-infra/apps/seed-drill"
failures = []


def run(case, items, seed, *, cutover=True):
    """Run the playbook once; return (result, bw state, seed path)."""
    directory = Path(tempfile.mkdtemp(prefix=f"import-seed-{case}-"))
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    (bin_dir / "bw").write_text(FAKE_BW)
    (bin_dir / "bw").chmod(0o755)
    state_path = directory / "bw-state.json"
    state_path.write_text(json.dumps({"items": items, "writes": []}))
    state_dir = directory / "state"
    state_dir.mkdir()
    if cutover:
        (state_dir / "cutover-complete").write_text("version=1\n")
    seed_path = directory / "seed.json"
    if seed is not None:
        seed_path.write_text(json.dumps(seed))
        seed_path.chmod(0o600)
    (directory / "apps").mkdir()
    extra = directory / "extra.json"
    extra.write_text(json.dumps({
        "seed_import_file": str(seed_path),
        "homelabinfra_config": {"infrastructure": {}},
        "load_config_config_dir": str(directory),
        "load_config_defaults_dir": str(ROOT / "ansible/vars"),
    }))
    env = os.environ.copy()
    env.update({
        "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
        "ANSIBLE_NOCOLOR": "1",
        "BW_SESSION": "fixture-session",
        "BITWARDENCLI_APPDATA_DIR": str(directory),
        "FAKE_BW_STATE": str(state_path),
        "HOMELABINFRA_VAULT_FILE": "",
        "LAB_STATE_DIR": str(state_dir),
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
    })
    result = subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(PLAYBOOK), "-e", f"@{extra}"],
        capture_output=True, text=True, check=False, env=env, cwd=ROOT / "ansible")
    result.text = " ".join((result.stdout + result.stderr).split())
    return result, json.loads(state_path.read_text()), seed_path


def check(label, condition, result=None):
    if condition:
        print(f"  ok  {label}")
        return
    failures.append(label)
    print(f"FAIL {label}")
    if result is not None:
        print("\n".join((result.stdout + result.stderr).splitlines()[-30:]))


def no_secret_printed(label, result):
    check(f"{label}: no seed value is printed",
          NEW not in result.stdout + result.stderr and OTHER not in result.stdout + result.stderr,
          result)


def stored(state):
    match = [i for i in state["items"] if i["name"] == ITEM]
    return {f["name"]: f["value"] for f in match[0]["fields"]} if match else None


def seed(value):
    return {"apps": {"seed-drill": {"admin_password": value}}}


def main():
    if not ANSIBLE.exists():
        print(f"import seed secrets test: {ANSIBLE} is missing", file=sys.stderr)
        return 1

    result, state, seed_path = run("before-cutover", [], seed(NEW), cutover=False)
    check("before cutover: the job fails", result.returncode != 0, result)
    check("before cutover: the message names Vaultwarden Cutover",
          "cutover-complete is absent" in result.text and "run Vaultwarden Cutover" in result.text,
          result)
    check("before cutover: the seed file is not read",
          "Seed import | Read the seed file" not in result.text, result)
    check("before cutover: the seed file is kept and nothing is written",
          seed_path.exists() and state["writes"] == [], result)

    result, state, seed_path = run("no-seed", [], None)
    check("no seed file: the job succeeds", result.returncode == 0, result)
    check("no seed file: it reports nothing to import",
          "there is nothing to import, and nothing was changed" in result.text, result)
    check("no seed file: nothing is written", state["writes"] == [], result)

    result, state, seed_path = run("new", [], seed(NEW))
    check("new item: the job succeeds", result.returncode == 0, result)
    check("new item: the item holds the seed value", stored(state) == {"admin_password": NEW},
          result)
    check("new item: the unused entry is reported",
          "apps.seed-drill (no config/apps/seed-drill.yml)" in result.text, result)
    check("new item: the seed file is deleted", not seed_path.exists(), result)
    no_secret_printed("new item", result)

    existing = [item(ITEM, {"admin_password": NEW})]
    result, state, seed_path = run("matching", existing, seed(NEW))
    check("matching item: the job succeeds", result.returncode == 0, result)
    check("matching item: nothing is written", state["writes"] == [], result)
    check("matching item: the job reports it as already matching",
          f"Already matching Vaultwarden, nothing written: {ITEM}" in result.text, result)
    check("matching item: the seed file is deleted", not seed_path.exists(), result)

    result, state, seed_path = run("conflict", existing, seed(OTHER))
    check("conflicting item: the job fails", result.returncode != 0, result)
    check("conflicting item: the message names the item and field",
          f"{ITEM} field admin_password" in result.text, result)
    check("conflicting item: the message names Import Seed Secrets to run again",
          "then run Import Seed Secrets again" in result.text
          and "Vaultwarden Cutover again" not in result.text, result)
    check("conflicting item: the stored value is kept and nothing is written",
          stored(state) == {"admin_password": NEW} and state["writes"] == [], result)
    check("conflicting item: the seed file is kept", seed_path.exists(), result)
    no_secret_printed("conflicting item", result)

    if failures:
        print(f"import seed secrets test: {len(failures)} failure(s)")
        return 1
    print("import seed secrets test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
