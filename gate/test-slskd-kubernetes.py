#!/usr/bin/env python3
"""Check slskd's Docker-default and Kubernetes hosting contract.

Guards against: an unsafe media path passing validation, or NFS validation running after directory creation."""

from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as REPO  # noqa: E402
ROLE = "ansible/roles/slskd"


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text())


def includes(tasks, target):
    return any(target in str(task.get("ansible.builtin.include_tasks", "")) for task in tasks)


def main():
    resolve = read_yaml(f"{ROLE}/tasks/resolve-kubernetes-media.yml")
    order = [str(t.get("ansible.builtin.include_tasks", "")) + str(t.get("ansible.builtin.file", ""))
             for t in resolve]
    safe = next(i for i, t in enumerate(resolve) if "safe absolute" in t["name"])
    guard = resolve[safe]["ansible.builtin.assert"]["that"]
    pattern = next(g for g in guard if "search('/(" in g).split("search('")[1].rsplit("')", 1)[0]
    import re
    for bad in ("/mnt/media/../../etc", "/mnt/media/./x", "/mnt/media/.."):
        assert re.search(pattern, bad), bad
    assert not re.search(pattern, "/mnt/media/down.loads/a..b")
    nfs = next(i for i, x in enumerate(order) if "resolve-media-nfs.yml" in x)
    made = next(i for i, x in enumerate(order) if "directory" in x)
    assert safe < nfs < made, "NFS validation must precede directory creation"
    print('slskd-kubernetes behavior checks passed')


if __name__ == '__main__':
    main()
