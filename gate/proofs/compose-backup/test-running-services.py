#!/usr/bin/env python3
"""Exercise backup's production state probe and restart conditions without Docker or PBS.

Compose mutations are recorded as facts; the upload is a controlled success/failure.
The real command task runs a fake Docker CLI, including its failure exit status.
"""
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / "gate/repo_root.py").exists()) / "gate"))
from repo_root import ROOT


def main():
    tasks = yaml.safe_load((ROOT / "ansible/tasks/backup/pbs-client-backup.yml").read_text())
    probe = next(t for t in tasks if t["name"].endswith("Read which Compose services are running"))
    lifecycle = next(t for t in tasks if "always" in t)
    stop = copy.deepcopy(lifecycle["block"][0])
    stop.pop("community.docker.docker_compose_v2")
    stop["ansible.builtin.set_fact"] = {"stopped": True}
    restart = copy.deepcopy(lifecycle["always"][0])
    module = restart.pop("community.docker.docker_compose_v2")
    restart["ansible.builtin.set_fact"] = {"restarted": module["services"]}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        docker = root / "docker"
        docker.write_text('#!/bin/sh\n[ "$*" = "compose ps --services --status running app worker" ] || exit 9\nprintf "%s" "$RUNNING"\nexit "$PROBE_RC"\n')
        docker.chmod(0o755)
        for running, expected in [("app\napp\nforeign\n", ["app"]), ("", []),
                                  ("app\nworker\n", ["app", "worker"])]:
            for upload_fails in [False, True]:
                exercise(root, probe, stop, restart, running, expected, upload_fails, 0)
        exercise(root, probe, stop, restart, "app\n", [], False, 1)
    print("Compose backup: mixed, replicated, all-running, empty, failed upload and failed probe passed")


def exercise(root, probe, stop, restart, running, expected, upload_fails, probe_rc):
    output = root / "result.yml"
    output.unlink(missing_ok=True)
    # Rescue observes state after the production always block, or a failed probe.
    play = [{"hosts": "localhost", "gather_facts": False,
             "vars": {"pbs_client_runtime": "docker", "_pbs_backup_services": ["app", "worker"],
                      "pbs_client_compose_project": str(root), "restarted": [], "stopped": False,
                      "caught": False},
             "tasks": [{"block": [probe, {"block": [stop, {
                 "ansible.builtin.assert": {"that": not upload_fails}}], "always": [restart]}],
                        "rescue": [{"ansible.builtin.set_fact": {"caught": True}}]},
                       {"ansible.builtin.copy": {"dest": str(output), "mode": "0600",
                        "content": "{{ {'stopped': stopped, 'restarted': restarted, 'caught': caught} | to_yaml }}"}}]}]
    path = root / "play.yml"
    path.write_text(yaml.safe_dump(play))
    result = subprocess.run([str(Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"),
                             "-i", "localhost,", "-c", "local", str(path)],
                            env=os.environ | {"PATH": str(root) + os.pathsep + os.environ["PATH"],
                                              "RUNNING": running, "PROBE_RC": str(probe_rc)},
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    state = yaml.safe_load(output.read_text())
    assert state["stopped"] == (probe_rc == 0), state
    assert sorted(state["restarted"]) == sorted(expected), state
    assert state["caught"] == (upload_fails or probe_rc != 0), state


if __name__ == "__main__":
    main()
