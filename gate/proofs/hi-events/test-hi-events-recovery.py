#!/usr/bin/env python3
"""Keep Hi.Events' database and storage in one safe native recovery unit."""

from pathlib import Path

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402


def main():
    defaults = (ROOT / "ansible/vars/app-defaults/hi-events.yml").read_text(encoding="utf-8")
    deploy = (ROOT / "ansible/roles/hi-events/tasks/kubernetes.yml").read_text(encoding="utf-8")
    restore = (ROOT / "ansible/roles/hi-events/tasks/restore-kubernetes.yml").read_text(encoding="utf-8")

    assert "methods: [native]" in defaults
    # Backup and restore go through the shared Kubernetes recovery pair
    # (gate/test-k8s-recovery-jobs.py renders them) with the PostgreSQL database step.
    for tasks in (deploy, restore):
        assert "k8s_database_step_source: registered" in tasks
    assert '- "{{ restore_target }}-redis"' in restore.split("restart:", 1)[1]

    print("Hi.Events backs up and restores its named database plus storage")


if __name__ == "__main__":
    main()
