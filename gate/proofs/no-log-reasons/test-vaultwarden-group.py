#!/usr/bin/env python3
"""Proof for #1058, Vaultwarden group: every hidden task gives an allowed reason.

- Each literal `no_log: true` in tasks/bitwarden/, tasks/vaultwarden/ and
  playbooks/maintenance/vaultwarden-*.yml starts its comment with `unmaskable:` or
  `registered after:`, and a `registered after:` task is followed in the same file by
  an include of register-secret.yml.
- The registration after `bw list items` in upsert-item.yml keeps every stored hidden
  field value and no plain one.
- secret-shape.py names a bad file's parse position without quoting the line, which
  could hold a secret.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

import yaml  # noqa: E402
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar  # noqa: E402

LITERAL = re.compile(r"^\s*no_log:\s*(true|True|yes)\b(?P<rest>.*)$")
ALLOWED = re.compile(r"^\s*#\s*(unmaskable|registered after):\s*\S")


def group_files() -> list[Path]:
    ansible = ROOT / "ansible"
    return sorted([*(ansible / "tasks/bitwarden").glob("*.yml"),
                   *(ansible / "tasks/vaultwarden").glob("*.yml"),
                   *(ansible / "playbooks/maintenance").glob("vaultwarden-*.yml")])


def check_reasons() -> None:
    problems = []
    for path in group_files():
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            match = LITERAL.match(line)
            if not match:
                continue
            rel = path.relative_to(ROOT)
            if not ALLOWED.match(match.group("rest")):
                problems.append(f"{rel}:{number}: no allowed reason: {line.strip()}")
            elif "registered after:" in line and not any(
                    "register-secret.yml" in later for later in lines[number:]):
                problems.append(f"{rel}:{number}: registered after, but nothing registers later")
    assert not problems, "\n".join(problems)


def check_candidate_registration() -> None:
    tasks = yaml.safe_load((ROOT / "ansible/tasks/bitwarden/upsert-item.yml").read_text())
    names = [task["name"] for task in tasks]
    listing = names.index("Vault | List exact-name item candidates")
    register = tasks[listing + 1]
    assert register["ansible.builtin.include_tasks"].endswith("register-secret.yml")
    stdout = json.dumps([
        {"name": "homelab-infra/x", "fields": [
            {"name": "token", "value": "stored-hidden-value", "type": 1},
            {"name": "user", "value": "admin", "type": 0}]},
        {"name": "homelab-infra/x-old"},
        {"name": "homelab-infra/x-empty", "fields": None},
    ])
    templar = Templar(loader=DataLoader(), variables={"_vault_candidates": {"stdout": stdout}})
    values = templar.template(register["vars"]["register_secret_values"])
    assert values == ["stored-hidden-value"], values


def check_secret_shape_errors() -> None:
    script = ROOT / "ansible/scripts/secret-shape.py"
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "app.yml"
        target.write_text("app:\n  password: proof-secret-value\n  list: [open\n")
        for mode in ("--extract", "--sanitize"):
            run = subprocess.run([sys.executable, str(script), mode, str(target)],
                                 capture_output=True, text=True)
            assert run.returncode == 2, (mode, run.returncode)
            assert "proof-secret-value" not in run.stdout + run.stderr, (mode, run.stderr)
            assert str(target) in run.stderr and "line" in run.stderr, (mode, run.stderr)


def main() -> None:
    check_reasons()
    check_candidate_registration()
    check_secret_shape_errors()
    print("Vaultwarden group no_log reasons proof passed")


if __name__ == "__main__":
    main()
