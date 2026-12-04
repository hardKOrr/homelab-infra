#!/usr/bin/env python3
"""The homelab output callback masks every known secret value in what a run prints.

Runs a real playbook under callback_plugins/homelab.py with three secrets: a vault
contract field (HOMELABINFRA_VAULT_FILE), a Seed-mode environment secret, and a value
registered through tasks/register-secret.yml. Each is printed by debug, failed with in
stderr and looped over, in plain, base64, URL-encoded and JSON-escaped form. Every form
must read *** and the rest of each message must be unchanged.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import yaml


REPO = Path(__file__).resolve().parents[1]
SECRETS = {
    "contract": 'fixture-contract-Ab+/="\\é&q=1',
    "seed": 'fixture-seed-Zx9+/"\\&k=v',
    "registered": 'fixture-registered-Qw7+/"\\&r=s',
}
# A contract field that names an account is not a secret and must stay readable.
CONTRACT_USER = "fixture-contract-user"


def forms(value):
    return {
        "plain": value,
        "base64": base64.b64encode(value.encode()).decode(),
        "url": quote(value, safe=""),
        "json": json.dumps(value)[1:-1],
    }


CASES = [
    {"label": f"{source}-{form}", "value": text}
    for source, value in SECRETS.items()
    for form, text in forms(value).items()
]

PLAYBOOK = [
    {
        "name": "Secret masking fixture",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars_files": ["cases.yml"],
        "tasks": [
            {
                "name": "Register the run-obtained secret",
                "ansible.builtin.include_tasks": str(REPO / "ansible/tasks/register-secret.yml"),
                "vars": {"register_secret_values": "{{ registered_secret }}"},
            },
            {
                "name": "Print every form",
                "ansible.builtin.debug": {
                    "msg": "debug-start {{ item.label }} {{ item.value }} debug-end user={{ contract_user }}",
                },
                "loop": "{{ cases }}",
            },
            {
                "name": "Fail with every form in stderr",
                "ansible.builtin.command": {
                    "argv": ["sh", "-c", 'printf "stderr-start %s %s stderr-end\\n" "$1" "$2" >&2; exit 3',
                             "sh", "{{ item.label }}", "{{ item.value }}"],
                },
                "loop": "{{ cases }}",
                "ignore_errors": True,
            },
            {
                "name": "Loop over every secret",
                "ansible.builtin.command": {"argv": ["true", "{{ item }}"]},
                "loop": "{{ cases | map(attribute='value') | list }}",
                "changed_when": True,
            },
            {
                "name": "Fail the run with the plain secret",
                "ansible.builtin.command": {
                    "argv": ["sh", "-c", 'echo "final-start $1 final-end" >&2; exit 4', "sh",
                             "{{ registered_secret }}"],
                },
            },
        ],
    }
]


def main():
    playbook_bin = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
    if not playbook_bin:
        print("FAIL: ansible-playbook not found")
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "vault.json").write_text(json.dumps({
            "apps": {"fixture": {"api_key": SECRETS["contract"], "username": CONTRACT_USER}},
        }), encoding="utf-8")
        (work / "cases.yml").write_text(yaml.safe_dump({
            "cases": CASES,
            "registered_secret": SECRETS["registered"],
            "contract_user": CONTRACT_USER,
        }), encoding="utf-8")
        (work / "playbook.yml").write_text(yaml.safe_dump(PLAYBOOK, sort_keys=False), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ANSIBLE_", "HOMELABINFRA_", "BW_", "LAB_"))}
        env.update({
            "ANSIBLE_CONFIG": str(REPO / "ansible/ansible.cfg"),
            "ANSIBLE_NOCOLOR": "1",
            "HOMELABINFRA_VAULT_FILE": str(work / "vault.json"),
            "LAB_MAIL_PASSWORD": SECRETS["seed"],
        })
        run = subprocess.run(
            [playbook_bin, "-v", "-i", "localhost,", str(work / "playbook.yml")],
            env=env, cwd=work, stdin=subprocess.DEVNULL, text=True, capture_output=True,
            check=False,
        )
    output = run.stdout + run.stderr
    if os.environ.get("GATE_MASKING_LOG"):
        Path(os.environ["GATE_MASKING_LOG"]).write_text(output, encoding="utf-8")
    errors = []
    if run.returncode != 2:
        errors.append(f"expected the final task to fail the run (rc 2), got rc {run.returncode}")
    for case in CASES:
        if case["value"] in output:
            errors.append(f"{case['label']} printed unmasked")
        for marker in (f"debug-start {case['label']} *** debug-end user={CONTRACT_USER}",
                       f"stderr-start {case['label']} *** stderr-end"):
            if marker not in output:
                errors.append(f"missing masked message: {marker}")
    for expected in ("final-start *** final-end", "(item=***)", "HOMELAB_RUN result=FAILED"):
        if expected not in output:
            errors.append(f"missing {expected!r}")
    if errors:
        print("\n".join(f"FAIL: {error}" for error in errors))
        print("---- output tail ----")
        print(output[-4000:])
        return 1
    print(f"PASS: {len(CASES)} secret forms masked in debug, stderr and loop output")
    return 0


if __name__ == "__main__":
    sys.exit(main())
