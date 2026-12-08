#!/usr/bin/env python3
"""The base firewall tasks must not publish the API settings as host facts.

Failure this guards: in Bootstrap Platform, the OPNsense base-rules step ran
`set_fact: fw_owner_prefix: "homelab-infra: base "` (and fw_base, fw_validate). A fact
outlives its play and beats the `vars:` of a later task, so Authentik's firewall wiring
searched for rules owned by "homelab-infra: base ", saw every base rule as an owned rule
it no longer declared, and deleted them; the runner lost its egress on the lab.
The three names are inputs a caller passes with `vars:`; no task file may set them as facts.
"""
import sys
import yaml

from repo_root import ROOT  # noqa: E402

NAMES = {"fw_base", "fw_validate", "fw_owner_prefix"}


def walk(node):
    if isinstance(node, list):
        for item in node:
            yield from walk(item)
    elif isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)


def main():
    bad = []
    for path in sorted((ROOT / "ansible").rglob("*.yml")):
        try:
            data = yaml.safe_load(path.read_text())
        except Exception:
            continue
        for task in walk(data):
            for module in ("ansible.builtin.set_fact", "set_fact"):
                facts = task.get(module)
                if isinstance(facts, dict) and NAMES & set(facts):
                    bad.append(f"{path.relative_to(ROOT)}: {sorted(NAMES & set(facts))}")
    if bad:
        print("firewall fact scope: set_fact publishes API settings that later plays inherit:")
        print("\n".join(bad))
        return 1
    print("firewall fact scope: no task publishes fw_base, fw_validate or fw_owner_prefix as a fact")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
