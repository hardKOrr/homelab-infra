#!/usr/bin/env python3
"""Check Open WebUI deployment bootstrap and native recovery wiring.

Checks: Open WebUI's default Docker bootstrap, Kubernetes PVC/workload/Ingress, cluster
firewall inputs, and shared backup wiring.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def task_named(tasks, name):
    return next(task for task in tasks if task.get("name") == name)


def open_webui_release_image_and_docker_bootstrap():
    defaults = yaml.safe_load(
        (ROOT / "ansible/vars/app-defaults/open-webui.yml").read_text(encoding="utf-8")
    )
    assert (
        defaults["open_webui_defaults"]["app"]["image"]
        == "ghcr.io/open-webui/open-webui:v0.11.4"
    )

    # Deploy is the shared deploy.yml; the role reads the backends the deploy-prepare hook
    # resolved on localhost through its defaults.
    role_defaults = (ROOT / "ansible/roles/open-webui/defaults/main.yml").read_text(encoding="utf-8")
    for name in ("ollama_instance", "litellm_instance", "ollama_url", "litellm_url"):
        assert f"open_webui_{name}: \"{{{{ hostvars['localhost'].open_webui_{name}" in role_defaults, name


def open_webui_kubernetes_deployment_uses_shared_operations():
    defaults = yaml.safe_load(
        (ROOT / "ansible/vars/app-defaults/open-webui.yml").read_text(encoding="utf-8")
    )["open_webui_defaults"]
    assert defaults["hosting"]["method"] == "docker"
    assert defaults["app"]["container_port"] == 8080
    assert defaults["app"]["data_mount_path"] == "/app/backend/data"
    assert defaults["app"]["storage"] > 0
    assert defaults["backup"]["application_consistent"] is True

    tasks = yaml.safe_load(
        (ROOT / "ansible/roles/open-webui/tasks/kubernetes.yml").read_text(encoding="utf-8")
    )
    cluster = task_named(tasks, "Open WebUI Kubernetes | Resolve the cluster and its API host")
    assert cluster["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/resolve-cluster.yml")
    # Deploy opens the declared access; the role neither includes nor edits it.
    assert "open-app-access" not in str(tasks)
    assert "'firewall'" not in str(tasks)
    apply = task_named(tasks, "Open WebUI Kubernetes | Apply the workload manifest")
    assert apply["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/apply-manifest.yml")
    backup = task_named(tasks, "Open WebUI Kubernetes | Configure the shared application backup")
    assert backup["ansible.builtin.include_tasks"].endswith("tasks/kubernetes/recovery-backup.yml")
    assert backup["vars"]["k8s_recovery"]["archives"] == [
        {"name": "data", "claim": "{{ instance }}-data"}
    ]
    assert backup["vars"]["k8s_recovery"]["stop"] == ["{{ instance }}"]

    manifest = (
        ROOT / "ansible/roles/open-webui/templates/kubernetes-manifest.yaml.j2"
    ).read_text(encoding="utf-8")
    assert "kind: PersistentVolumeClaim" in manifest
    assert "storageClassName:" not in manifest
    assert "mountPath: {{ app_config.app.data_mount_path }}" in manifest
    assert "containerPort: {{ app_config.app.container_port }}" in manifest
    assert "path: /health" in manifest
    assert "kind: Ingress" in manifest
    assert "name: {{ instance }}-key" in manifest

    # This route must permit the pod's node address to reach the selected Ollama endpoint.
    egress = {e["name"]: e for e in defaults["firewall"]["egress"]}
    assert egress["upstream-ollama"]["upstream"] == "upstreams.ollama"
    assert egress["upstream-litellm"]["upstream"] == "upstreams.litellm"


def open_webui_recovery_uploads_through_the_shared_client():
    script = (ROOT / "ansible/roles/open-webui/files/open-webui-recovery").read_text(
        encoding="utf-8"
    )
    config = (
        ROOT / "ansible/roles/open-webui/templates/open-webui-recovery.env.j2"
    ).read_text(encoding="utf-8")
    tasks = yaml.safe_load(
        (ROOT / "ansible/roles/open-webui/tasks/main.yml").read_text(encoding="utf-8")
    )

    # PBS credentials live only in the shared client's root-only settings.
    assert "PBS_CLIENT_CONFIG=" in config and "PBS_PASSWORD" not in config
    assert '"$PBS_CLIENT_SCRIPT" backup --id "$OPEN_WEBUI_BACKUP_ID" --no-prune data.pxar:' in script
    assert "PRAGMA integrity_check" in script
    install = task_named(tasks, "Open WebUI | Install the shared PBS client and this instance's settings")
    assert install["ansible.builtin.include_tasks"].endswith("tasks/backup/pbs-client-script.yml")
    assert install["vars"]["pbs_client_runtime"] == "{{ open_webui_runtime }}"
    render = task_named(tasks, "Open WebUI | Render root-only recovery configuration")
    assert tasks.index(install) < tasks.index(render)


def legacy_upstream_selection_reaches_the_firewall_declaration():
    """A selection made as app.ollama.instance / app.litellm_instance lands in app.upstreams."""
    import json, subprocess, tempfile
    play = [{
        "hosts": "localhost", "gather_facts": False,
        "vars": {
            "instance": "webui",
            "app_config": {"app": {"upstreams": {"ollama": "", "litellm": ""},
                                   "ollama": {"instance": "ola"}, "litellm_instance": "llm"}},
            "homelabinfra_infra": {"apps": {
                "ola": {"provider": "ollama", "host": "198.51.100.62", "port": 11434},
                "llm": {"provider": "litellm", "host": "198.51.100.63", "port": 4000}}}},
        "tasks": [
            {"ansible.builtin.include_tasks": str(ROOT / "ansible/tasks/app-wiring/open-webui-upstreams.yml")},
            {"ansible.builtin.debug": {"msg": "UP={{ app_config.app.upstreams | to_json }}"}}],
    }]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "play.yml"
        path.write_text(yaml.safe_dump(play))
        ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
        out = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                             capture_output=True, text=True, check=False).stdout
    flat = out.replace("\\", "")
    assert '"ollama": "ola"' in flat and '"litellm": "llm"' in flat, out[-1500:]



if __name__ == "__main__":
    legacy_upstream_selection_reaches_the_firewall_declaration()
    open_webui_release_image_and_docker_bootstrap()
    open_webui_kubernetes_deployment_uses_shared_operations()
    open_webui_recovery_uploads_through_the_shared_client()
    print("ok Open WebUI Docker and Kubernetes deployment and shared recovery wiring")
