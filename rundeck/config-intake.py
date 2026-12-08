#!/usr/bin/env python3
"""Take an operator's prepared config directory into the runner's config/.

rundeck/bootstrap-rundeck.sh runs this inside the runner (with the Ansible venv's python,
which has PyYAML) once it has pushed LAB_CONFIG_DIR's files to a staging directory there.

Usage:
  config-intake.py get FILE KEY.PATH
      Print the scalar at KEY.PATH in FILE, or nothing when it is absent.
  config-intake.py same-key FILE PUBKEY
      Exit 0 when FILE's ansible.ssh_public_key is absent or is PUBKEY (type and key
      material; the comment is ignored), else name the mismatch and exit 1. Guests get
      the configured key while the runner connects with its own, so they must agree.
  config-intake.py known-hosts SEED DEST
      Add SEED's known_hosts entries (the network device host keys a workstation bring-up
      recorded) to DEST, keeping DEST's own; DEST is written mode 0600. When a host in both
      has different keys, name the device (the host alias without hli-), write nothing and
      exit 1.
  config-intake.py apply --source DIR --dest DIR [--set FILE:KEY.PATH=VALUE ...]
                        [--defaults JSON] [--force]
      DIR holds proxmox.yml, infrastructure.yml and optionally apps/*.yml.

apply's rules, in order:
  - When DEST already holds proxmox.yml and infrastructure.yml and --force is not given,
    nothing is written: the runner's config stands, and that is reported.
  - Otherwise proxmox.yml and infrastructure.yml are copied, and each apps/<name>.yml the
    source supplies replaces DEST's copy; every other file in DEST/apps/ is kept.
  - DEFAULTS maps a file name to the values the bootstrap discovered or generated
    ({"proxmox.yml": {"proxmox": {"nodes": {...}}}}), from --defaults and each --set. A
    key the supplied file sets is kept as it is; a key it leaves out is added.
    proxmox.nodes is one value: a supplied node list is never extended. Added keys are inserted as text, so
    the operator's comments and layout survive; a file the text insertion cannot
    reproduce exactly is rewritten from its parsed form instead, and that is reported.
Each line of output names a file and what happened to it. No value is printed.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

import yaml

REQUIRED = ("proxmox.yml", "infrastructure.yml")
# Mappings taken whole: a supplied value is the operator's complete answer.
ATOMIC = {("proxmox", "nodes")}


def load(text: str, name: str) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise SystemExit(f"config intake: {name} is not valid YAML{where}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SystemExit(f"config intake: {name} must be a mapping")
    return data


def missing(config: dict, defaults: dict, prefix=()) -> list[tuple[tuple, object]]:
    """Each (path, value) in defaults whose key config leaves out; config wins otherwise."""
    out = []
    for key, value in defaults.items():
        if key not in config or config[key] is None:
            out.append((prefix + (key,), value))
        elif (isinstance(value, dict) and isinstance(config[key], dict)
              and prefix + (key,) not in ATOMIC):
            out.extend(missing(config[key], value, prefix + (key,)))
    return out


def merged(config: dict, additions) -> dict:
    result = copy.deepcopy(config)
    for path, value in additions:
        target = result
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = copy.deepcopy(value)
    return result


def _mapping_node(root, path):
    node = root
    for key in path:
        if not isinstance(node, yaml.MappingNode):
            return None
        node = next((v for k, v in node.value if getattr(k, "value", None) == key), None)
    return node


def insert(text: str, path: tuple, value) -> str | None:
    """Insert path[-1]: value into the block mapping at path[:-1]; None when it cannot."""
    root = yaml.compose(text) if text.strip() else None
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    parent = path[:-1]
    if root is None:
        if parent:
            return None
        indent, at = 0, len(lines)
    else:
        node = _mapping_node(root, parent)
        if not isinstance(node, yaml.MappingNode) or node.flow_style or not node.value:
            return None
        if any(getattr(k, "value", None) == path[-1] for k, _ in node.value):
            return None  # present but empty: a second copy of the key would be a duplicate
        indent = node.value[0][0].start_mark.column
        if not parent:
            at = len(lines)
        else:
            end = node.end_mark
            before = lines[end.line][: end.column] if end.line < len(lines) else ""
            at = end.line if before.strip() == "" else end.line + 1
            # Comments and blank lines just above the next outer key belong to it.
            while at > 0 and at - 1 < len(lines):
                previous = lines[at - 1]
                stripped = previous.lstrip()
                if stripped and not stripped.startswith("#"):
                    break
                if stripped.startswith("#") and len(previous) - len(stripped) >= indent:
                    break
                at -= 1
    block = yaml.safe_dump({path[-1]: value}, default_flow_style=False, sort_keys=False,
                           width=4096)
    block = "".join(" " * indent + line if line.strip() else line
                    for line in block.splitlines(keepends=True))
    return "".join(lines[:at]) + block + "".join(lines[at:])


def fill(text: str, name: str, defaults: dict) -> tuple[str, list[str], bool]:
    """Return (new text, added key paths, rewritten) for one supplied file."""
    config = load(text, name)
    additions = missing(config, defaults)
    if not additions:
        return text, [], False
    expected = merged(config, additions)
    candidate = text
    for path, value in additions:
        candidate = insert(candidate, path, value) if candidate is not None else None
    if candidate is not None:
        try:
            if yaml.safe_load(candidate) == expected:
                return candidate, [".".join(p) for p, _ in additions], False
        except yaml.YAMLError:
            pass
    rewritten = ("# Rewritten by rundeck/config-intake.py while adding the keys the supplied\n"
                 "# file left out; its comments could not be kept.\n"
                 + yaml.safe_dump(expected, default_flow_style=False, sort_keys=False))
    return rewritten, [".".join(p) for p, _ in additions], True


def parse_set(defaults: dict, spec: str) -> None:
    name, sep, assignment = spec.partition(":")
    path, eq, value = assignment.partition("=")
    if not sep or not eq or not path:
        raise SystemExit(f"config intake: --set takes FILE:KEY.PATH=VALUE, not {spec.split('=')[0]}")
    target = defaults.setdefault(name, {})
    keys = path.split(".")
    for key in keys[:-1]:
        target = target.setdefault(key, {})
    target[keys[-1]] = value


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".intake-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply(source: Path, dest: Path, defaults: dict, force: bool) -> list[str]:
    report = []
    if all((dest / name).exists() for name in REQUIRED) and not force:
        return ["kept the runner's config/ unchanged: it already holds proxmox.yml and "
                "infrastructure.yml (FORCE_CONFIG=1 replaces them from the config directory)"]
    absent = [name for name in REQUIRED if not (source / name).is_file()]
    if absent:
        raise SystemExit("config intake: the config directory has no " + " or ".join(absent))
    staged = {}
    for name in REQUIRED:
        text, added, rewritten = fill((source / name).read_text(), name,
                                      defaults.get(name) or {})
        staged[name] = text
        line = f"copied {name}"
        if added:
            line += " and added " + ", ".join(added)
        if rewritten:
            line += " (rewritten: comments not kept)"
        report.append(line)
    apps = sorted((source / "apps").glob("*.yml")) if (source / "apps").is_dir() else []
    for app in apps:
        load(app.read_text(), f"apps/{app.name}")
    for name, text in staged.items():
        write(dest / name, text)
    for app in apps:
        target = dest / "apps" / app.name
        verb = "replaced" if target.exists() else "copied"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(app, target)
        os.chmod(target, 0o640)
        report.append(f"{verb} apps/{app.name}")
    return report


def get(path: Path, key: str) -> str:
    node = load(path.read_text(), path.name) if path.exists() else {}
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    return "" if node is None or isinstance(node, (dict, list)) else str(node)


def same_key(path: Path, pubkey: str) -> bool:
    configured = get(path, "ansible.ssh_public_key")
    return not configured or configured.split()[:2] == pubkey.split()[:2]


def host_keys(text: str) -> dict[str, set[tuple[str, str]]]:
    """known_hosts lines by host: {host: {(type, key)}}. Comments and blanks are skipped."""
    out: dict[str, set[tuple[str, str]]] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[0].startswith("#"):
            continue
        for host in fields[0].split(","):
            out.setdefault(host, set()).add((fields[1], fields[2]))
    return out


def known_hosts(seed: Path, dest: Path) -> list[str]:
    """Merge SEED into DEST; return the devices whose entries differ (nothing written then)."""
    theirs = seed.read_text() if seed.is_file() else ""
    ours = dest.read_text() if dest.is_file() else ""
    have = host_keys(ours)
    conflicts = sorted(host.removeprefix("hli-") for host, keys in host_keys(theirs).items()
                       if host in have and have[host] != keys)
    if conflicts:
        return conflicts
    lines = ours.splitlines()
    for line in theirs.splitlines():
        fields = line.split()
        if len(fields) >= 3 and not fields[0].startswith("#") and line not in lines \
                and not all(h in have for h in fields[0].split(",")):
            lines.append(line)
    text = "\n".join(lines) + "\n" if lines else ""
    if text != ours or not dest.is_file():
        tmp = dest.with_name(dest.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, dest)
    os.chmod(dest, 0o600)
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("get")
    g.add_argument("file", type=Path)
    g.add_argument("key")
    k = sub.add_parser("same-key")
    k.add_argument("file", type=Path)
    k.add_argument("pubkey")
    h = sub.add_parser("known-hosts")
    h.add_argument("seed", type=Path)
    h.add_argument("dest", type=Path)
    a = sub.add_parser("apply")
    a.add_argument("--source", type=Path, required=True)
    a.add_argument("--dest", type=Path, required=True)
    a.add_argument("--defaults", type=Path)
    a.add_argument("--set", action="append", default=[])
    a.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.command == "get":
        print(get(args.file, args.key))
        return 0
    if args.command == "same-key":
        if same_key(args.file, args.pubkey):
            return 0
        print(f"{args.file.name}: ansible.ssh_public_key is not the public half of the "
              "runner's platform key", file=sys.stderr)
        return 1
    if args.command == "known-hosts":
        conflicts = known_hosts(args.seed, args.dest)
        if conflicts:
            print(f"{args.seed} has a different host key than {args.dest} for: "
                  f"{', '.join(conflicts)}; nothing was written", file=sys.stderr)
            return 1
        print(f"{args.dest}: holds every host key in {args.seed}")
        return 0
    defaults = json.loads(args.defaults.read_text()) if args.defaults else {}
    for spec in args.set:
        parse_set(defaults, spec)
    for line in apply(args.source, args.dest, defaults, args.force):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
