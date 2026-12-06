#!/usr/bin/env python3
"""Refuse a literal `no_log: true` that gives no reason, on a task of any module.

`no_log: true` hides a failed task's whole result, so the run stops without saying why.
The output callback masks known and registered secrets (ansible/README.md), so a task
keeps a literal `no_log: true` only with a trailing comment on that line saying why masking
does not cover it, for example `no_log: true  # base64 of the bearer token is not masked`.
A templated `no_log` value is left alone.

Usage: check-no-log.py [file ...]  checks the given task files, or every `ansible/**/*.yml`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
PLAIN = {"assert", "fail", "debug", "stat", "file", "wait_for", "find", "ping"}  # named in messages only
NESTED = ("block", "rescue", "always", "tasks", "pre_tasks", "post_tasks", "handlers")
UNMASKABLE = re.compile(r"^unmaskable:\s*\S")
REGISTERED = re.compile(r"^registered after:\s*\S")
LITERAL_TRUE = re.compile(r"^\s*no_log:\s*(true|True|yes)\s*(#\s*(?P<reason>\S.*))?$")


def module(keys: dict) -> str | None:
    for key in keys:
        short = key.rsplit(".", 1)[-1]
        if key.startswith(("ansible.builtin.", "ansible.legacy.")) or "." not in key:
            if short in PLAIN:
                return short
    return None


def walk(node, lines: list[str], path: Path, problems: list[str], counts: dict) -> None:
    if not isinstance(node, yaml.SequenceNode):
        return
    for index, item in enumerate(node.value):
        if not isinstance(item, yaml.MappingNode):
            continue
        keys = {k.value: (k, v) for k, v in item.value}
        for nested in NESTED:
            if nested in keys:
                walk(keys[nested][1], lines, path, problems, counts)
        if "no_log" not in keys:
            continue
        name = module(keys) or "task"
        line_no = keys["no_log"][0].start_mark.line
        match = LITERAL_TRUE.match(lines[line_no])
        if not match:
            continue
        counts["hidden"] += 1
        rel = path.relative_to(REPO) if path.is_relative_to(REPO) else path
        where = f"{rel}:{line_no + 1}: {name}"
        reason = (match.group("reason") or "").strip()
        if UNMASKABLE.match(reason):
            continue
        if REGISTERED.match(reason):
            following = node.value[index + 1] if index + 1 < len(node.value) else None
            if not registers(following):
                problems.append(f"{where} says `registered after:` but the next task does not "
                                "include register-secret.yml")
            continue
        problems.append(f"{where} hides its failure; remove no_log (the callback masks known "
                        "secrets; register others with tasks/register-secret.yml), or end the "
                        "line with `# unmaskable: <form>` or `# registered after: <what>` "
                        "followed by a register-secret.yml include")


def registers(task) -> bool:
    """True when the task is an include or import of a register-secret.yml file."""
    if not isinstance(task, yaml.MappingNode):
        return False
    for key, value in task.value:
        if not key.value.rsplit(".", 1)[-1].startswith(("include_tasks", "import_tasks")):
            continue
        target = value.value if isinstance(value, yaml.ScalarNode) else ""
        if isinstance(value, yaml.MappingNode):
            target = " ".join(v.value for k, v in value.value
                              if k.value == "file" and isinstance(v, yaml.ScalarNode))
        if target.strip().endswith("register-secret.yml"):
            return True
    return False


def check(paths: list[Path]) -> tuple[list[str], int]:
    problems: list[str] = []
    counts = {"hidden": 0}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        try:
            root = yaml.compose(text)
        except yaml.YAMLError:
            continue  # yamllint and ansible-lint report the syntax
        walk(root, text.split("\n"), path, problems, counts)
    return problems, counts["hidden"]


def main(argv: list[str]) -> int:
    paths = [Path(a).resolve() for a in argv] or sorted((REPO / "ansible").rglob("*.yml"))
    problems, hidden = check(paths)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"check-no-log: {hidden} literal no_log task(s), "
          f"{len(problems)} without a reason")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
