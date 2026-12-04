#!/usr/bin/env python3
"""Check Deemix's Docker-default and Kubernetes hosting config and dispatch.

gate/test-deemix-kubernetes.py runs the in-container settings edit."""

from pathlib import Path

import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as REPO  # noqa: E402


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text())


def includes(tasks, target):
    return any(target in str(task.get("ansible.builtin.include_tasks", "")) for task in tasks)


def main():
    defaults = read_yaml("ansible/vars/app-defaults/deemix.yml")["deemix_defaults"]
    assert defaults["hosting"]["method"] == "docker"
    client = defaults["backup"]["client"]
    for key in ("image", "key_url", "repository", "suite", "component"):
        assert client.get(key), f"backup.client.{key} missing"

    # Deploy runs through playbooks/apps/deploy.yml (gate/app-matrix.yml); the Kubernetes
    # share is resolved by the role's deploy-prepare hook.
    prepare = read_yaml("ansible/roles/deemix/tasks/deploy-prepare.yml")
    assert includes(prepare, "resolve-kubernetes-media.yml")

    resolve = read_yaml("ansible/roles/deemix/tasks/resolve-kubernetes-media.yml")
    share = next(t for t in resolve if "resolve-media-nfs.yml" in str(t.get("ansible.builtin.include_tasks")))
    # The download directory is mounted at the Docker stack's fixed container path.
    assert share["vars"]["k8s_media_mounts"][0]["path"] == "/downloads"

    kubernetes = read_yaml("ansible/roles/deemix/tasks/kubernetes.yml")
    prepare_volumes = next(
        t for t in kubernetes if "prepare-media-volumes.yml" in str(t.get("ansible.builtin.include_tasks"))
    )["vars"]["k8s_media_shares"]
    assert "'mount_path': share.path" in prepare_volumes and "'read_only': false" in prepare_volumes
    backup = next(
        t for t in kubernetes if "tasks/kubernetes/recovery-backup.yml" in str(t.get("ansible.builtin.include_tasks"))
    )
    claim = backup["vars"]["k8s_recovery"]["archives"][0]
    assert claim["name"] == "data" and claim["claim"] == "{{ instance }}-config"
    manifest = (REPO / "ansible/roles/deemix/templates/manifest.yaml.j2").read_text()
    assert "mountPath" in manifest and "DEEMIX_SINGLE_USER" in manifest

    restore = read_yaml("ansible/roles/deemix/tasks/restore.yml")
    assert includes(restore, "restore-kubernetes.yml") and includes(restore, "restore-guest.yml")
    job = read_yaml("ansible/roles/deemix/tasks/restore-kubernetes.yml")[0]
    assert job["vars"]["k8s_recovery"]["archives"][0]["claim"] == "{{ restore_target }}-config"


if __name__ == "__main__":
    main()
