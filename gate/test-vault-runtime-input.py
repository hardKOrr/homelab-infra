#!/usr/bin/env python3
"""Keep vault-runtime's direct and opaque stdin modes aligned.

Guards against: vault-runtime's direct and opaque stdin modes disagreeing."""

import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar
from remove_plan import load_playbook


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "ansible/scripts/vault-runtime.py"


def main():
    init_plugin_loader()
    items = [{
        "name": "homelab-infra/apps/canary",
        "fields": [{"name": "app_key", "value": "fixture-app-key"}],
    }]
    source = json.dumps(items)
    direct = subprocess.run(
        [sys.executable, str(RUNTIME)], input=source, text=True,
        capture_output=True, check=False,
    )
    encoded = subprocess.run(
        [sys.executable, str(RUNTIME), "--base64-stdin"],
        input=base64.b64encode(source.encode()).decode(), text=True,
        capture_output=True, check=False,
    )
    assert direct.returncode == 0, direct.stderr
    assert encoded.returncode == 0, encoded.stderr
    assert json.loads(encoded.stdout) == json.loads(direct.stdout)

    invalid = subprocess.run(
        [sys.executable, str(RUNTIME), "--base64-stdin"],
        input="not-base64%%%", text=True, capture_output=True, check=False,
    )
    assert invalid.returncode == 2
    assert "Bitwarden item input must be valid base64" in invalid.stderr
    assert "not-base64" not in invalid.stderr

    newline = subprocess.run(
        [sys.executable, str(RUNTIME), "--base64-stdin"],
        input=base64.b64encode(source.encode()).decode() + "\n", text=True,
        capture_output=True, check=False,
    )
    assert newline.returncode == 2
    assert "Bitwarden item input must be valid base64" in newline.stderr

    restore = load_playbook(ROOT / "ansible/playbooks/maintenance/restore-app.yml")[0]
    parser_task = next(
        task for task in restore["pre_tasks"]
        if task.get("name") == "Parse the refreshed Vaultwarden runtime contract"
    )
    parser_command = parser_task["ansible.builtin.command"]
    assert parser_command["stdin_add_newline"] is False
    assert parser_command["argv"][-1] == "--base64-stdin"
    assert "| b64encode" in parser_command["stdin"]

    plays = load_playbook(ROOT / "ansible/playbooks/maintenance/restore-app.yml")
    reconcile_play = next(
        play for play in plays
        if play.get("name") == "Restore App | Establish intended connections after a verified new restore"
    )
    reconcile = reconcile_play["tasks"][0]
    allocate, write_snapshot, reconcile_task = reconcile["block"]
    assert allocate["ansible.builtin.tempfile"]["state"] == "file"
    assert reconcile_task["ansible.builtin.command"]["argv"][0] == (
        "{{ ansible_playbook_python | dirname }}/ansible-playbook"
    )
    # Restore hooks replace credentials after lab-run captures its startup snapshot.
    live_vault = {"apps": {"restored-target": {"token": "restored-fixture-token"}}}
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "vault.json"
        templar = Templar(loader=DataLoader(), variables={
            "homelabinfra_vault": live_vault, "_ra_reconcile_vault": {"path": str(snapshot)},
        })
        write = write_snapshot["ansible.builtin.command"]
        snapshot.touch(mode=0o600)
        written = subprocess.run(
            [sys.executable, *templar.template(write["argv"][1:])],
            input=templar.template(write["stdin"]), text=True, capture_output=True, check=True,
        )
        assert written.stdout == "" and write_snapshot["no_log"] is True
        child_path = templar.template(reconcile_task["environment"]["HOMELABINFRA_VAULT_FILE"])
        assert child_path == str(snapshot)
        assert reconcile["always"][0]["ansible.builtin.file"] == {
            "path": write["argv"][-1], "state": "absent",
        }

        load_task = next(
            task for task in yaml.safe_load((ROOT / "ansible/tasks/load-user-vars.yml").read_text())
            if task["name"] == "Resolve the in-memory Vaultwarden contract"
        )
        templar.available_variables = load_task["vars"] | {"hostvars": {"localhost": {}}}
        with patch.dict("os.environ", {"HOMELABINFRA_VAULT_FILE": child_path}):
            assert templar.template(load_task["ansible.builtin.set_fact"]["homelabinfra_vault"]) == live_vault
        with patch.dict("os.environ", {"HOMELABINFRA_VAULT_FILE": ""}):
            assert templar.template(load_task["ansible.builtin.set_fact"]["homelabinfra_vault"]) == {}
    # The child gets only the snapshot path, never the contract, and its own homelab
    # callback masks its output, so the task shows a failed reconciliation's cause.
    assert set(reconcile_task["environment"]) == {"ANSIBLE_CONFIG", "HOMELABINFRA_VAULT_FILE"}
    assert "no_log" not in reconcile_task
    print("Vault runtime stdin and snapshot input checks passed")


if __name__ == "__main__":
    main()
