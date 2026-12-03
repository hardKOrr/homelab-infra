#!/usr/bin/env python3
"""Keep application config access behind tasks/apps/load-config.yml."""

from pathlib import Path
import re

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


ROOT = Path(__file__).resolve().parents[1] / "ansible"
LOADER = Path("tasks/apps/load-config.yml")
PROTECTED_PATH = re.compile(
    r"(?:^|[/\s'\"\{])app-defaults/|/app-defaults(?=['\"]|$)"
    r"|(?:^|/)config/apps(?!/(?:http|tls|dynamic_dns|dns_records)(?:/|$))(?=[/'\"\s]|$)"
    r"|\b\w*config_(?:dir|root)\b[^\n]*?['\"]?/apps(?:/|['\"])"
)
FILE_GLOB = re.compile(
    r"""\b(?:lookup|query|q)\(\s*['"](?:ansible\.builtin\.)?fileglob['"]\s*,[^;]*?"""
    r"""(?:/app-defaults/\*\.ya?ml|/apps/(?:\*\.ya?ml|\.backups/\*))['"]"""
)
FILE_READ = re.compile(r"""\b(?:lookup|query|q)\(\s*['"](?:ansible\.builtin\.)?file['"]""")
# These two jobs pass a destination to the shared instance-file writer.
WRITER_PATHS = {
    Path("playbooks/maintenance/configure-app.yml"): {"_instance_file"},
    Path("tasks/recovery/restore-app-target.yml"): {"new_target_config_dir"},
}
WRITE_FIELDS = {("copy", "dest"), ("template", "dest"), ("file", "path")}
MESSAGE_KEYS = {"msg", "fail_msg", "success_msg", "name", "url", "config_write_content"}


def violations(node, path, keys=()):
    if isinstance(node, MappingNode):
        for key, value in node.value:
            if isinstance(key, ScalarNode):
                field = key.value.removeprefix("ansible.builtin.")
                if field == "load_app_config":
                    yield key.start_mark.line + 1
                yield from violations(value, path, (*keys, field))
    elif isinstance(node, SequenceNode):
        for child in node.value:
            yield from violations(child, path, keys)
    elif isinstance(node, ScalarNode):
        value = node.value
        if not PROTECTED_PATH.search(value):
            return
        if FILE_READ.search(value):
            yield node.start_mark.line + 1
            return
        if not PROTECTED_PATH.search(FILE_GLOB.sub("", value)):
            return
        # File writes and prose that refers to the config file are allowed.
        field = keys[-1] if keys else ""
        if (field in MESSAGE_KEYS or field in WRITER_PATHS.get(path, set())
                or keys[-2:] in WRITE_FIELDS):
            return
        yield node.start_mark.line + 1


def main():
    bad = set()
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if path.suffix not in {".yml", ".yaml"} or rel == LOADER:
            continue
        text = path.read_text()
        if "app-defaults" not in text and "/apps" not in text and "load_app_config" not in text:
            continue
        for node in yaml.compose_all(text):
            bad.update(f"{rel}:{line}" for line in violations(node, rel))
    for finding in sorted(bad):
        print(f"{finding}: read app configuration through {LOADER}")
    if not bad:
        print("check-app-config-reads: all direct config reads use the shared loader")
    return bool(bad)


if __name__ == "__main__":
    raise SystemExit(main())
