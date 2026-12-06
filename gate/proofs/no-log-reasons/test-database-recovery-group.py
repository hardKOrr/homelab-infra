#!/usr/bin/env python3
"""Proof for #1058, database and recovery group: every hidden task gives an allowed reason.

- Each literal `no_log: true` in tasks/database/, tasks/recovery/ and
  playbooks/maintenance/restore-app.yml starts its comment with `unmaskable:` or
  `registered after:`, and a `registered after:` task is directly followed by an include
  of register-secret.yml.
- The tasks that hand a password onward (provision.yml, resolve-app-database.yml,
  drill-canary.yml, kubernetes-recovery-step.yml, restore-app-load.yml) register it first.
- The registration after the refreshed `bw list items` in restore-app-target.yml keeps
  every stored hidden field value and no plain one.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

import yaml  # noqa: E402
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar  # noqa: E402

LITERAL = re.compile(r"^\s*no_log:\s*(true|True|yes)\b(?P<rest>.*)$")
ALLOWED = re.compile(r"^\s*#\s*(unmaskable|registered after):\s*\S")
TASK = re.compile(r"^\s*- name:")
ANSIBLE = ROOT / "ansible"


def group_files() -> list[Path]:
    return sorted([*(ANSIBLE / "tasks/database").glob("*.yml"),
                   *(ANSIBLE / "tasks/recovery").glob("*.yml"),
                   ANSIBLE / "playbooks/maintenance/restore-app.yml"])


def tasks_of(data) -> list[dict]:
    """Every task mapping in a task file or playbook, blocks flattened, in file order."""
    found = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        if "tasks" in item or "pre_tasks" in item:
            for key in ("pre_tasks", "tasks", "post_tasks"):
                found.extend(tasks_of(item.get(key)))
            continue
        found.append(item)
        for key in ("block", "rescue", "always"):
            found.extend(tasks_of(item.get(key)))
    return found


def includes_register(task: dict) -> bool:
    target = task.get("ansible.builtin.include_tasks") or task.get("include_tasks") or ""
    return str(target).endswith("register-secret.yml")


def check_reasons() -> None:
    problems = []
    for path in group_files():
        rel = path.relative_to(ROOT)
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            match = LITERAL.match(line)
            if not match:
                continue
            if not ALLOWED.match(match.group("rest")):
                problems.append(f"{rel}:{number}: no allowed reason: {line.strip()}")
            elif "registered after:" in line:
                rest = lines[number:]
                start = next((i for i, later in enumerate(rest) if TASK.match(later)), None)
                stop = next((i for i, later in enumerate(rest[start + 1:], start + 1)
                             if TASK.match(later)), len(rest)) if start is not None else 0
                if start is None or not any("register-secret.yml" in later
                                            for later in rest[start:stop]):
                    problems.append(f"{rel}:{number}: registered after, "
                                    "but the next task does not register")
    assert not problems, "\n".join(problems)


def registration_before(path: str, name: str) -> dict:
    tasks = tasks_of(yaml.safe_load((ANSIBLE / path).read_text(encoding="utf-8")))
    names = [task.get("name") for task in tasks]
    index = names.index(name)
    earlier = [task for task in tasks[:index] if includes_register(task)]
    assert earlier, f"{path}: nothing registers before {name!r}"
    return earlier[-1]


def check_passwords_registered_first() -> None:
    cases = {
        "tasks/database/provision.yml": "Database | Store application connection fields in Vaultwarden",
        "tasks/database/resolve-app-database.yml": "Database target | Record the target and its matching client image",
        "tasks/database/drill-canary.yml": "Database canary | Resolve the Redis password",
        "tasks/database/kubernetes-recovery-step.yml": "Database recovery step | Read the in-namespace server",
        "tasks/recovery/restore-app-load.yml": "Resolve source n8n recovery key without exposing it in evidence",
    }
    for path, name in cases.items():
        registration_before(path, name)

    step = registration_before("tasks/database/kubernetes-recovery-step.yml",
                               "Database recovery step | Read the server")
    templar = Templar(loader=DataLoader(), variables={
        "k8s_database_step_root_password": "root-secret",
        "k8s_database_step_restored_password": "restored-secret",
        "k8s_database_step_config": {"app": {"database_password": "app-secret"}},
    })
    values = templar.template(step["vars"]["register_secret_values"])
    assert values == ["root-secret", "restored-secret", "app-secret"], values


def check_refreshed_item_registration() -> None:
    register = registration_before("tasks/recovery/restore-app-target.yml",
                                   "Parse the refreshed Vaultwarden runtime contract")
    stdout = json.dumps([
        {"name": "homelab-infra/apps/x", "fields": [
            {"name": "database_password", "value": "stored-hidden-value", "type": 1},
            {"name": "database_user", "value": "x", "type": 0}]},
        {"name": "homelab-infra/apps/y"},
        {"name": "homelab-infra/apps/z", "fields": None},
    ])
    templar = Templar(loader=DataLoader(),
                      variables={"_ra_refreshed_vault_items": {"stdout": stdout}})
    values = templar.template(register["vars"]["register_secret_values"])
    assert values == ["stored-hidden-value"], values


def main() -> None:
    check_reasons()
    check_passwords_registered_first()
    check_refreshed_item_registration()
    print("Database and recovery group no_log reasons proof passed")


if __name__ == "__main__":
    main()
