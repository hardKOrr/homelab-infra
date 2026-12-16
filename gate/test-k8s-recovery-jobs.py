#!/usr/bin/env python3
"""Render the shared Kubernetes backup CronJob and restore Job, then each app's use of them.

The shared pair owns the PBS client environment, its tmpfs, the PBS trust, recovery-point
identity and retention, the read-only preview and the restore order. Each app supplies
archives, an optional database step, owner and the Deployments to stop; the per-app check
renders the app's own inputs through the shared pair.

Guards against: the shared Kubernetes backup and restore Jobs losing PBS trust, retention, or restore order.
"""

import importlib.util
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

ROOT = Path(__file__).resolve().parents[1]
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
# The database step reads the shared client script through the `file` lookup.
init_plugin_loader()
BACKUP = ROOT / "ansible/templates/kubernetes/recovery-backup.yaml.j2"
RESTORE = ROOT / "ansible/templates/kubernetes/recovery-restore.yaml.j2"
STEP = ROOT / "ansible/tasks/database/kubernetes-recovery-step.yml"
ENGINES = ROOT / "ansible/tasks/providers/database"
SCALE = ROOT / "ansible/scripts/kubernetes-recovery-scale.py"
SCALE_SPEC = importlib.util.spec_from_file_location("kubernetes_recovery_scale", SCALE)
SCALE_SCRIPT = importlib.util.module_from_spec(SCALE_SPEC)
SCALE_SPEC.loader.exec_module(SCALE_SCRIPT)
FINGERPRINT = ":".join(["AA"] * 32)
CLIENT = {
    "image": "buildpack-deps:bookworm-curl",
    "key_url": "https://example.test/proxmox-release.gpg",
    "repository": "http://example.test/debian/pbs-client",
    "suite": "bookworm",
    "component": "main",
}
# Archive names are part of every recovery point already in PBS. Changing one strands them.
APPS = {
    "bookstack": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": "mariadb",
                  "archives": ["storage"]},
    "maintainerr": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": None,
                    "archives": ["config"]},
    "jellyseerr": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": None,
                   "archives": ["config"]},
    "hi-events": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": "postgresql",
                  "archives": ["storage"]},
    "litellm": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": "postgresql",
                "archives": ["config"]},
    "mixpost": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml", "engine": "namespace-mysql",
                "archives": ["storage"]},
    "n8n": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml",
            "engine": "postgresql", "archives": ["data"]},
    "karakeep": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml",
                 "engine": None, "archives": ["data"], "stop": ["src"]},
    "actual-budget": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml",
                      "engine": None, "archives": ["data"], "stop": ["src"]},
    "navidrome": {"file": "kubernetes.yml", "restore": "restore-kubernetes.yml",
                  "engine": None, "archives": ["data"], "stop": ["src"]},
}


def render(text, variables):
    variables = {**yaml.safe_load((ROOT / "ansible/vars/pbs-client.yml").read_text()), **variables}
    client = variables.get("app_config", {}).get("backup", {}).get("client", {})
    resolved = variables["pbs_client_defaults"] | client
    resolved["image"] = resolved["image"].format(suite=resolved["suite"], version=resolved["suites"][resolved["suite"]]["version"])
    variables["pbs_client_resolved"] = resolved
    return Templar(loader=DataLoader(), variables=variables).template(text)


def flatten(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            yield from flatten(task.get(key))


def tasks_of(path):
    return list(flatten(yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))))


def task_named(tasks, name):
    return next(task for task in tasks if task.get("name") == name)


def recovery_ansible_root():
    apply = task_named(tasks_of("ansible/tasks/kubernetes/recovery-backup.yml"),
                       "k8s backup | Apply the backup CronJob")
    root = render(apply["vars"]["_k8s_recovery_ansible_root"], {
        "role_path": str(ROOT / "ansible/roles/karakeep"),
    })
    assert Path(root).resolve() == (ROOT / "ansible").resolve()
    manifest_source = apply["vars"]["k8s_manifest"]
    assert "_k8s_recovery_ansible_root" in manifest_source
    assert "playbook_dir" not in manifest_source
    return root


def database_steps():
    """Render the step's real set_facts and return one step per database kind."""
    tasks = tasks_of(STEP.relative_to(ROOT))
    registered = task_named(tasks, "Database recovery step | Read the application login")
    namespace = task_named(tasks, "Database recovery step | Read the in-namespace server")
    describe = task_named(tasks, "Database recovery step | Describe the step")

    def step(kds):
        return render(describe["ansible.builtin.set_fact"]["k8s_database_step"], {
            "_kds": kds, "ansible_search_path": [str(STEP.parent)],
        })

    def engine(name):
        # What providers/database.yml sets: the engine's provider.yml, its name and folder.
        folder = ENGINES / name
        info = yaml.safe_load((folder / "provider.yml").read_text(encoding="utf-8"))
        return info | {"name": name, "dir": str(folder)}

    def target(provider, image):
        info = engine(provider)
        return render(registered["ansible.builtin.set_fact"]["_kds"], {
            "database_app_target": {
                "provider": provider, "instance": f"{provider}-app", "host": "192.0.2.10",
                "port": 5432 if provider == "postgresql" else 3306, "name": "app",
                "role": "app", "password": "", "client_image": image,
                "client_script": info["dir"] + "/" + info["client_script"],
                "dump_file": info["dump_file"], "dump_glob": info["dump_glob"],
            },
            # The canonical item's password is read through the instance's merged config.
            "k8s_database_step_config": {"app": {"database_password": "fixture-db-password"}},
        })

    postgres = step(target("postgresql", "docker.io/library/postgres:16-alpine"))
    mariadb = step(target("mariadb", "docker.io/library/mariadb:11.4"))
    mysql = step(render(namespace["ansible.builtin.set_fact"]["_kds"], {
        "k8s_database_step_instance": "mp",
        "k8s_database_step_root_password": "root-secret",
        "k8s_database_step_config": {"app": {"database": {"name": "mixpost",
                                                          "image": "mysql:8.4"}}},
        "database_engine_info": engine("mysql"),
    }))

    scripts = {"postgresql": ENGINES / "postgresql/database-client.sh",
               "mysql-compatible": ENGINES / "_mysql-compatible/database-client.sh"}
    for database, client in ((postgres, "postgresql"), (mariadb, "mysql-compatible"),
                             (mysql, "mysql-compatible")):
        # One client for guests and Jobs: the engine's script ships in the Job's Secret.
        script = scripts[client].read_text(encoding="utf-8")
        assert database["secret_data"]["database-client.sh"] == script.rstrip("\n")
        assert database["secret_files"] == [{"key": "database-client.sh",
                                             "path": "database-client.sh"}]
        assert database["secret_env"] == {"DB_PASSWORD": "db-password"}
        for body in ("dump", "load", "inspect"):
            assert "/etc/recovery-credentials/database-client.sh" in database[body], body
        load = database["load"]
        assert load.index(" verify ") < load.index(" restore ")
    # The client is the server's own image, so pg_restore accepts what pg_dump wrote.
    assert postgres["image"] == "docker.io/library/postgres:16-alpine"
    assert postgres["env"] == {"DB_ENGINE": "postgresql", "DB_HOST": "192.0.2.10",
                               "DB_PORT": "5432", "DB_NAME": "app", "DB_USER": "app"}
    assert postgres["secret_data"]["db-password"] == "fixture-db-password"
    # Existing recovery points hold these file names.
    assert postgres["dump"].endswith('dump "${DUMP_DIR}/${DB_NAME}.dump"')
    # A drill target's database name need not be the source's, whose name the dump carries.
    assert 'set -- "${DUMP_DIR}"/*.dump' in postgres["load"]
    assert mariadb["image"] == "docker.io/library/mariadb:11.4"
    assert mariadb["env"]["DB_ENGINE"] == "mariadb"
    assert mariadb["dump"].endswith('dump "${DUMP_DIR}/database.sql"')
    assert mysql["image"] == "mysql:8.4"
    assert mysql["env"] == {"DB_ENGINE": "mysql", "DB_HOST": "mp-db", "DB_PORT": "3306",
                            "DB_NAME": "mixpost", "DB_USER": "root"}
    assert mysql["secret_data"]["db-password"] == "root-secret"
    assert 'set -- "${DUMP_DIR}"/database.sql' in mysql["load"]
    return {"postgresql": postgres, "namespace-mysql": mysql, "mariadb": mariadb}


def backup_all_documents(archives, database, instance="app", stop=None, stop_replicas=None,
                         backup_config=None):
    recovery = {"archives": archives, "database": database, "stop": stop or []}
    if stop_replicas is not None:
        recovery["stop_replicas"] = stop_replicas
    resolve = task_named(tasks_of("ansible/tasks/kubernetes/recovery-backup.yml"),
                         "k8s backup | Resolve the backup's identity and destination")
    kr = render(resolve["ansible.builtin.set_fact"]["_kr"], {
        "instance": instance,
        "app_config": {"backup": backup_config if backup_config is not None else {
            "backup_id": instance, "schedule": "0 3 * * *", "timeout_seconds": 3600,
            "retention_days": 14, "scratch_size": 2, "client": CLIENT,
        }},
        "k8s_pbs_repository": "token@pbs:store", "k8s_pbs_datastore": "store",
        "k8s_recovery": recovery,
        "homelabinfra_config": {"timezone": "UTC"},
        "homelabinfra_infra": {"notifications": {
            "provider": "none", "host": "", "topic": "homelab",
        }},
        "_kr_notify_command": "",
    })
    text = render(BACKUP.read_text(encoding="utf-8"), {
        "_kr": kr, "instance": instance, "k8s_namespace": f"app-{instance}",
        "k8s_pbs_fingerprint": FINGERPRINT,
        "_k8s_recovery_ansible_root": recovery_ansible_root(),
        # A deeply nested caller makes a playbook_dir-relative lookup fail.
        "playbook_dir": str(ROOT / "unrelated/nested/maintenance/playbook"),
    })
    return list(yaml.safe_load_all(text))


def backup_documents(archives, database, instance="app", stop=None, stop_replicas=None,
                     backup_config=None):
    documents = backup_all_documents(archives, database, instance, stop, stop_replicas,
                                    backup_config)
    return (next(d for d in documents if d["kind"] == "ConfigMap"),
            next(d for d in documents if d["kind"] == "CronJob"))


def dump_archive_input_is_valid(archive, database):
    """Evaluate the shared task's Jinja assertions for one declared opt-in archive."""
    task = task_named(tasks_of("ansible/tasks/kubernetes/recovery-backup.yml"),
                      "k8s backup | Validate writable dump archive declarations")
    recovery = {"archives": [archive]}
    if database is not None:
        recovery["database"] = database
    items = render(task["loop"], {"k8s_recovery": recovery})
    if not items:
        return True
    assert len(items) == 1
    context = {"item": items[0], "k8s_recovery": recovery}
    checks = [render("{{ " + expression + " }}", context)
              for expression in task["ansible.builtin.assert"]["that"]]
    return all(checks)


def restore_pod(mode, archives, database, target="app", backup_config=None):
    kr = {
        "mode": mode, "job_name": f"{target}-restore-{mode}", "target": target,
        "timeout": 900, "secret": f"{target}-restore", "backup_id": "source",
        "snapshot": "host/source/2026-10-27T03:00:00Z", "scratch_gi": 2, "client": CLIENT,
        "archives": archives, "database": database,
    }
    if backup_config is not None:
        resolve = task_named(tasks_of("ansible/tasks/kubernetes/recovery-restore.yml"),
                             "k8s restore | Resolve the restore's identity")
        kr = render(resolve["ansible.builtin.set_fact"]["_kr"], {
            "restore_target": target,
            "restore_overwrite": mode == "restore",
            "restore_snapshot": kr["snapshot"],
            "instance": "source",
            "app_config": {"backup": backup_config},
            "restore_target_config": {"backup": backup_config},
            "k8s_recovery": {"archives": archives, "database": database},
        })
    job = yaml.safe_load(render(RESTORE.read_text(encoding="utf-8"), {
        "k8s_restore_job": kr, "k8s_pbs_repository": "token@pbs:store",
        "k8s_pbs_fingerprint": FINGERPRINT,
    }))
    assert job["kind"] == "Job" and job["spec"]["backoffLimit"] == 0
    pod = job["spec"]["template"]["spec"]
    return pod, pod.get("initContainers", []) + pod["containers"]


def assert_client_tmpfs(pod, container):
    # The client's cache and temporary files need O_TMPFILE, which the container overlay
    # refuses with os error 95.
    env = {e["name"]: e for e in container.get("env", [])}
    assert env["HOME"]["value"] == "/root"
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    assert mounts["client-tmp"] == "/tmp" and mounts["client-cache"] == "/root/.cache"
    volumes = {v["name"]: v for v in pod["volumes"]}
    for name in ("client-tmp", "client-cache"):
        assert volumes[name]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}


def shared_pair(steps):
    postgres = steps["postgresql"]
    archives = [{"name": "data", "claim": "app-storage", "owner": "1000:1000"},
                {"name": "config", "config_map": "app-config"}]

    trust, cronjob = backup_documents(archives, postgres)
    assert trust["metadata"]["name"] == "pbs-backup-trust"
    assert trust["data"]["fingerprint"] == FINGERPRINT
    for document in (trust, cronjob):
        assert document["metadata"]["labels"]["homelab-infra.io/pbs-fingerprint"] == "managed"
    assert cronjob["spec"]["concurrencyPolicy"] == "Forbid"
    assert cronjob["spec"]["timeZone"] == "UTC"
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["initContainers"]] == ["dump"]
    assert next(c for c in pod["initContainers"] if c["name"] == "dump")["image"] == "docker.io/library/postgres:16-alpine"
    push = pod["containers"][0]
    script = push["args"][0]
    assert_client_tmpfs(pod, push)
    env = {e["name"]: e for e in push["env"]}
    # Deploy PBS refreshes this ConfigMap; a months-old CronJob follows a renewed cert.
    assert env["PBS_FINGERPRINT"]["valueFrom"]["configMapKeyRef"] == {
        "name": "pbs-backup-trust", "key": "fingerprint"}
    assert env["PBS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "app-backup"
    for archive in ("database.pxar:/recovery/database", "data.pxar:/volumes/data",
                    "config.pxar:/volumes/config"):
        assert archive in script, archive
    # A same-day pre-restore backup must not prune the point being restored.
    assert '--keep-last 2 --keep-daily "${RETENTION_DAYS}"' in script
    assert all(m.get("readOnly") for m in push["volumeMounts"]
               if m["name"].startswith("volume-"))
    dump = next(c for c in pod["initContainers"] if c["name"] == "dump")
    assert not any(m["name"].startswith("volume-") for m in dump["volumeMounts"])
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["volume-data"]["persistentVolumeClaim"] == {
        "claimName": "app-storage", "readOnly": True}
    assert volumes["volume-config"]["configMap"]["name"] == "app-config"

    _, cronjob = backup_documents([{"name": "config", "claim": "app-data"}], {})
    ordinary_pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert "initContainers" not in ordinary_pod
    assert ordinary_pod["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in ordinary_pod
    assert ordinary_pod["volumes"][-1]["persistentVolumeClaim"] == {
        "claimName": "app-data", "readOnly": True}

    # Only the database dump container can prepare an explicitly selected PVC. Its
    # volume-level read-only flag is omitted, while the PBS push mount stays read-only.
    dump_archive = {"name": "redis", "claim": "app-redis-recovery",
                    "dump_writable": True}
    _, cronjob = backup_documents([dump_archive], steps["postgresql"])
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    dump = next(c for c in pod["initContainers"] if c["name"] == "dump")
    push = pod["containers"][0]
    dump_mount = next(m for m in dump["volumeMounts"] if m["name"] == "volume-redis")
    push_mount = next(m for m in push["volumeMounts"] if m["name"] == "volume-redis")
    assert dump_mount == {"name": "volume-redis", "mountPath": "/volumes/redis"}
    assert push_mount == {"name": "volume-redis", "mountPath": "/volumes/redis",
                         "readOnly": True}
    assert {v["name"]: v for v in pod["volumes"]}["volume-redis"][
        "persistentVolumeClaim"] == {"claimName": "app-redis-recovery"}

    assert dump_archive_input_is_valid(dump_archive, steps["postgresql"])
    assert dump_archive_input_is_valid({"name": "redis", "claim": "app-redis",
                                        "dump_writable": False}, None)
    assert not dump_archive_input_is_valid({"name": "redis", "dump_writable": True},
                                           steps["postgresql"])
    assert not dump_archive_input_is_valid({"name": "redis", "claim": "",
                                           "dump_writable": True}, steps["postgresql"])
    assert not dump_archive_input_is_valid({"name": "redis", "claim": "app-redis",
                                           "config_map": "redis-config",
                                           "dump_writable": True}, steps["postgresql"])
    assert not dump_archive_input_is_valid(dump_archive, None)
    assert not dump_archive_input_is_valid({"name": "redis", "claim": "app-redis",
                                           "dump_writable": "true"}, steps["postgresql"])

    quiesced = backup_all_documents([{"name": "data", "claim": "app-storage"}], {},
                                    "app", ["app"], stop_replicas=3)
    service_account = next(d for d in quiesced if d["kind"] == "ServiceAccount")
    role = next(d for d in quiesced if d["kind"] == "Role")
    binding = next(d for d in quiesced if d["kind"] == "RoleBinding")
    cronjob = next(d for d in quiesced if d["kind"] == "CronJob")
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert {entry["name"]: entry for entry in pod["containers"][0]["env"]}[
        "K8S_RECOVERY_STOP_REPLICAS"]["value"] == "3"
    assert service_account["metadata"]["name"] == "app-backup"
    assert role["rules"] == [
        {"apiGroups": ["apps"], "resources": ["deployments"],
         "resourceNames": ["app"], "verbs": ["get", "patch"]},
        {"apiGroups": ["apps"], "resources": ["deployments/scale"],
         "resourceNames": ["app"], "verbs": ["get", "patch"]},
    ]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "app-backup",
                                     "namespace": "app-app"}]
    assert pod["serviceAccountName"] == "app-backup"
    assert pod["automountServiceAccountToken"] is True
    assert pod["terminationGracePeriodSeconds"] == 330
    push = pod["containers"][0]
    assert "kubernetes-recovery-scale.py stop" in push["args"][0]
    assert "kubernetes-recovery-scale.py start" in push["args"][0]
    scale_script = (ROOT / "ansible/scripts/kubernetes-recovery-scale.py").read_text(
        encoding="utf-8").rstrip("\n")
    assert scale_script in push["args"][0]
    assert 'K8S_RECOVERY_DEPLOYMENTS' in [entry["name"] for entry in push["env"]]

    actual_budget_docs = backup_all_documents(
        [{"name": "data", "claim": "actual-budget-data"}], {},
        "actual-budget", ["actual-budget"], stop_replicas=1,
    )
    actual_budget = {item["kind"]: item for item in actual_budget_docs}
    assert {"ServiceAccount", "Role", "RoleBinding"} <= set(actual_budget)
    assert actual_budget["Role"]["rules"] == [
        {"apiGroups": ["apps"], "resources": ["deployments"],
         "resourceNames": ["actual-budget"], "verbs": ["get", "patch"]},
        {"apiGroups": ["apps"], "resources": ["deployments/scale"],
         "resourceNames": ["actual-budget"], "verbs": ["get", "patch"]},
    ]
    actual_pod = actual_budget["CronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert actual_pod["serviceAccountName"] == "actual-budget-backup"
    actual_script = actual_pod["containers"][0]["args"][0]
    assert "kubernetes-recovery-scale.py stop" in actual_script
    assert "kubernetes-recovery-scale.py start" in actual_script
    assert actual_script.index("python3 /tmp/kubernetes-recovery-scale.py stop") < (
        actual_script.index("proxmox-backup-client backup")
    )
    assert actual_script.index("set -eu") < actual_script.index(
        "python3 /tmp/kubernetes-recovery-scale.py stop"
    )
    assert scale_script in actual_script
    actual_env = {item["name"]: item for item in actual_pod["containers"][0]["env"]}
    assert actual_env["K8S_RECOVERY_DEPLOYMENTS"]["value"] == '["actual-budget"]'
    assert actual_env["K8S_RECOVERY_STOP_REPLICAS"]["value"] == "1"
    assert '"K8S_RECOVERY_STOP_REPLICAS", "1"' in actual_script
    assert 'homelab-infra.io/recovery-state' in actual_script
    assert "if current == 0:" in actual_script
    assert "current = replicas" in actual_script

    def backup_cycle(initial_replicas, initial_recovery_state=None):
        state = {"replicas": initial_replicas, "annotations": {}}
        if initial_recovery_state:
            state["annotations"][SCALE_SCRIPT.RECOVERY_STATE_ANNOTATION] = (
                initial_recovery_state
            )
        operations = []

        def fake_scale_api(method, namespace, deployment, scale=False, payload=None):
            assert namespace == "app-actual-budget"
            assert deployment == "actual-budget"
            if method == "GET":
                replicas = state["replicas"]
                return {
                    "spec": {"replicas": replicas},
                    "metadata": {"annotations": state["annotations"], "generation": 1},
                    "status": {"observedGeneration": 1, "replicas": replicas,
                               "availableReplicas": replicas},
                }
            assert method == "PATCH"
            if scale:
                state["replicas"] = payload["spec"]["replicas"]
                operations.append(("replicas", state["replicas"]))
            else:
                for key, value in payload["metadata"]["annotations"].items():
                    if value is None:
                        state["annotations"].pop(key, None)
                    else:
                        state["annotations"][key] = value
                    operations.append(("recovery-state", value))
            return {}

        with patch.object(SCALE_SCRIPT, "api", side_effect=fake_scale_api):
            SCALE_SCRIPT.stop("app-actual-budget", ["actual-budget"], 1)
            SCALE_SCRIPT.start("app-actual-budget", ["actual-budget"], 1)
        assert operations[-3:] == [
            ("replicas", 0), ("replicas", 1),
            ("recovery-state", None),
        ]
        assert state["replicas"] == 1
        assert SCALE_SCRIPT.RECOVERY_STATE_ANNOTATION not in state["annotations"]
        return operations

    normal = backup_cycle(1)
    assert normal[:2] == [("recovery-state", SCALE_SCRIPT.BACKUP_QUIESCED),
                          ("replicas", 0)]
    interrupted = backup_cycle(0, SCALE_SCRIPT.BACKUP_QUIESCED)
    assert interrupted[0] == ("replicas", 0)

    def refuse_backup(replicas, recovery_state):
        state = {"replicas": replicas, "annotations": {}}
        if recovery_state:
            state["annotations"][SCALE_SCRIPT.RECOVERY_STATE_ANNOTATION] = recovery_state
        calls = []

        def fake_scale_api(method, namespace, deployment, scale=False, payload=None):
            assert method == "GET"
            calls.append(method)
            return {"spec": {"replicas": state["replicas"]},
                    "metadata": {"annotations": state["annotations"]}}

        with patch.object(SCALE_SCRIPT, "api", side_effect=fake_scale_api):
            try:
                SCALE_SCRIPT.stop("app-actual-budget", ["actual-budget"], 1)
            except RuntimeError as error:
                assert "refusing" in str(error)
            else:
                raise AssertionError("backup accepted a Deployment that should be held")
        assert calls == ["GET"]

    refuse_backup(0, None)
    refuse_backup(0, "restore-in-progress")
    refuse_backup(0, "restore-failed")
    refuse_backup(1, "restore-failed")

    resume_calls = []

    def fake_restore_hold_api(method, namespace, deployment, scale=False, payload=None):
        assert method == "GET"
        resume_calls.append(method)
        return {"spec": {"replicas": 0}, "metadata": {"annotations": {
            SCALE_SCRIPT.RECOVERY_STATE_ANNOTATION: "restore-failed",
        }}}

    with patch.object(SCALE_SCRIPT, "api", side_effect=fake_restore_hold_api):
        try:
            SCALE_SCRIPT.start("app-actual-budget", ["actual-budget"], 1)
        except RuntimeError as error:
            assert "refusing to resume" in str(error)
        else:
            raise AssertionError("backup exit handler resumed a restore-held Deployment")
    assert resume_calls == ["GET"]

    # Plan: the same client path into scratch, with the target read-only.
    pod, containers = restore_pod("plan", archives, postgres)
    assert [c["name"] for c in containers] == ["preview", "inspect"]
    preview = containers[0]["args"][0]
    assert 'proxmox-backup-client restore "${SNAPSHOT}" index.json /recovery/index.json' in preview
    assert 'proxmox-backup-client catalog dump "${SNAPSHOT}"' in preview
    assert "find /volumes" not in preview.replace("find \"$1\"", "")
    assert_client_tmpfs(pod, containers[0])
    assert all(m.get("readOnly") for m in containers[0]["volumeMounts"]
               if m["name"].startswith("volume-"))
    claims = [v["persistentVolumeClaim"] for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert claims == [{"claimName": "app-storage", "readOnly": True}]

    # Restore: the database loads before any volume is touched.
    pod, containers = restore_pod("restore", archives, postgres)
    assert [c["name"] for c in containers] == ["stage", "load", "replace"]
    assert [c["name"] for c in pod["initContainers"]] == ["stage", "load"]
    stage, load, replace = (c["args"][0] for c in containers)
    assert 'restore "${SNAPSHOT}" database.pxar /recovery/database' in stage
    assert 'restore "${SNAPSHOT}" config.pxar /recovery/config' in stage
    assert "RECOVERY_CONFIGMAP config" in stage
    assert "/volumes/" not in stage
    assert "database-client.sh restore" in load
    assert replace.index("find /volumes/data -mindepth 1 -delete") < replace.index(
        'restore "${SNAPSHOT}" data.pxar /volumes/data')
    assert "chown -R 1000:1000 /volumes/data" in replace
    for container in (containers[0], containers[2]):
        assert_client_tmpfs(pod, container)
    claims = [v["persistentVolumeClaim"] for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert claims == [{"claimName": "app-storage"}]

    _, containers = restore_pod("restore", [{"name": "config", "claim": "app-data"}], {})
    assert [c["name"] for c in containers] == ["replace"]
    _, containers = restore_pod("restore", [{"name": "config", "config_map": "app-config"}],
                                postgres)
    assert [c["name"] for c in containers] == ["stage", "load"]

    _, containers = restore_pod("restore", [{"name": "storage", "claim": "app-storage"}],
                                steps["namespace-mysql"])
    load = containers[1]
    assert load["image"] == "mysql:8.4"
    assert {"name": "credentials", "mountPath": "/etc/recovery-credentials",
            "readOnly": True} in load["volumeMounts"]
    assert {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {
        "name": "app-restore", "key": "db-password"}}} in load["env"]

    _, cronjob = backup_documents(
        [{"name": "storage", "claim": "bookstack-config"}], steps["mariadb"], "bookstack"
    )
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    dump = next(c for c in pod["initContainers"] if c["name"] == "dump")
    assert dump["image"] == "docker.io/library/mariadb:11.4"
    assert "database-client.sh dump" in dump["args"][0]
    assert "database.pxar:/recovery/database" in pod["containers"][0]["args"][0]
    assert "storage.pxar:/volumes/storage" in pod["containers"][0]["args"][0]

    # WordPress needs its database dump and wp-content archive from the same stopped
    # application state. Quiesce in the dump init container, then restart from the push
    # container's exit trap, even if installing the PBS client fails.
    wordpress_docs = backup_all_documents(
        [{"name": "content", "claim": "wordpress-content", "owner": "33:33"}],
        steps["mariadb"], "wordpress", ["wordpress"],
    )
    wordpress_cronjob = next(doc for doc in wordpress_docs if doc["kind"] == "CronJob")
    wordpress_pod = wordpress_cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    dump_script = next(c for c in wordpress_pod["initContainers"] if c["name"] == "dump")["args"][0]
    assert dump_script.index("kubernetes-recovery-scale.py stop") < dump_script.index(
        "database-client.sh dump")
    assert "trap 'resume_after_dump_failure' EXIT" in dump_script
    assert "kubernetes-recovery-scale.py start" in dump_script
    push_script = wordpress_pod["containers"][0]["args"][0]
    assert push_script.index("K8S_RECOVERY_STOPPED=true") < push_script.index(
        "proxmox-backup-client backup")
    assert "application/json-patch+json" in push_script
    assert "python3 /tmp/kubernetes-recovery-scale.py start" not in push_script
    assert push_script.index("trap 'on_exit $?' EXIT") < push_script.index(
        "proxmox-backup-client backup")
    assert "database.pxar:/recovery/database" in push_script
    assert "content.pxar:/volumes/content" in push_script


def restore_tasks():
    tasks = tasks_of("ansible/tasks/kubernetes/recovery-restore.yml")
    selectors = task_named(tasks, "k8s restore | Read each stopped Deployment's pod selector")
    mark = task_named(tasks, "k8s restore | Mark the target Deployments as restore-in-progress")
    assert selectors["when"] == "restore_overwrite | bool"
    assert "get" in selectors["ansible.builtin.command"]["argv"]
    assert mark["when"] == "restore_overwrite | bool"
    assert "homelab-infra.io/recovery-state=restore-in-progress" in (
        mark["ansible.builtin.command"]["argv"]
    )
    wait = task_named(tasks, "k8s restore | Wait for the application pods to go away")
    selector = next(arg for arg in wait["ansible.builtin.command"]["argv"] if str(arg).startswith("--selector="))
    item = {"stdout": '{"app.kubernetes.io/component":"web","app.kubernetes.io/instance":"t"}'}
    assert render(selector, {"item": item}) == (
        "--selector=app.kubernetes.io/component=web,app.kubernetes.io/instance=t")
    assert "--field-selector=status.phase!=Succeeded,status.phase!=Failed" in wait["ansible.builtin.command"]["argv"]

    read = task_named(tasks, "k8s restore | Read the restored ConfigMaps from the job's output")
    log = ("[pod/t-restore-run/stage] RECOVERY_CONFIGMAP config config.yaml YWJj\n"
           "[pod/t-restore-run/stage] RECOVERY_CONFIGMAP other x.yaml ZGVm\n")
    found = render(read["ansible.builtin.set_fact"]["_kr_configmaps"], {
        "k8s_job_log": log, "item": {"name": "config", "config_map": "t-config"}})
    found = {name: [list(match) for match in matches] for name, matches in found.items()}
    assert found == {"t-config": [["config.yaml", "YWJj"]]}, found
    apply = task_named(tasks, "k8s restore | Apply the restored ConfigMaps")
    # The same server-side apply as Deploy, so the next Deploy reports no change.
    assert "--server-side" in apply["ansible.builtin.command"]["argv"]
    manifest = yaml.safe_load(render(apply["ansible.builtin.command"]["stdin"], {
        "item": {"key": "t-config", "value": found["t-config"]}, "restore_target": "t"}))
    assert manifest["metadata"]["name"] == "t-config"
    assert manifest["data"] == {"config.yaml": "abc"}

    # A failed restore leaves every stopped Deployment at zero.
    keep = task_named(tasks, "k8s restore | Keep the target stopped")
    assert "--replicas=0" in keep["ansible.builtin.command"]["argv"]
    failed = task_named(tasks, "k8s restore | Mark the target Deployments as restore-failed")
    assert "homelab-infra.io/recovery-state=restore-failed" in (
        failed["ansible.builtin.command"]["argv"]
    )
    assert failed["failed_when"] is False
    clear = task_named(tasks, "k8s restore | Clear the target restore marker")
    assert "homelab-infra.io/recovery-state-" in clear["ansible.builtin.command"]["argv"]
    names = [task.get("name", "") for task in tasks]
    order = ["k8s restore | Stop the target application", "k8s restore | Run the restore job",
             "k8s restore | Apply the restored ConfigMaps",
             "k8s restore | Run the app's after-restore tasks",
             "k8s restore | Start the target application again",
             "k8s restore | Wait for the target application to come back",
             "k8s restore | Clear the target restore marker",
             "k8s restore | Mark the restore complete"]
    assert [names.index(name) for name in order] == sorted(names.index(name) for name in order)
    assert names.index(mark["name"]) < names.index("k8s restore | Stop the target application")
    assert names.index(failed["name"]) < names.index(keep["name"])


def include_vars(tasks, shared_file, key="k8s_recovery"):
    include = next(task for task in tasks
                   if str(task.get("ansible.builtin.include_tasks", "")).endswith(shared_file))
    return include["vars"][key]


def app_render(app, spec, steps):
    role_name = spec.get("role", app)
    role = ROOT / "ansible/roles" / role_name
    tasks = tasks_of(f"ansible/roles/{role_name}/tasks/{spec['file']}")
    template = role / "templates/manifest.yaml.j2"  # else the shared workload: <instance>-<name>
    manifest = template.read_text(encoding="utf-8") if template.exists() else " ".join(
        "{{ instance }}-" + v["name"]
        for v in include_vars(tasks, "single-container.yml", "k8s_app").get("volumes", []))
    configmap = role / "templates/configmap.yaml.j2"  # the shared workload's extra ConfigMap
    if configmap.exists():
        manifest += configmap.read_text(encoding="utf-8")
    assert not any((role / f"templates/{name}.yaml.j2").exists() for name in ("backup-cronjob", "restore-job"))
    database = steps[spec["engine"]] if spec["engine"] else {}
    variables = {
        "instance": "src", "restore_target": "dst", "k8s_database_step": database,
        "role_path": str(role),
        "playbook_dir": str(ROOT / "ansible/playbooks/apps"),
        "karakeep_fqdn": "src.example.test",
        "karakeep_data_uid": 1000, "karakeep_data_gid": 1000,
        "_navidrome_uid": 1000, "_navidrome_gid": 1000,
        "app_config": {"app": {
            "database": {"name": "db", "provider": "mariadb"},
            "database_host": "database.example.test", "database_port": 3306,
            "database_user": "bookstack", "database_password": "fixture-password",
            "puid": 1000, "pgid": 1000,
        }},
        "restore_target_config": {"app": {
            "database": {"name": "db", "provider": "mariadb"},
            "database_host": "database.example.test", "database_port": 3306,
            "database_user": "bookstack", "database_password": "fixture-password",
            "puid": 1000, "pgid": 1000,
        }},
    }

    # Exercise Navidrome's production defaults, rather than masking missing recovery
    # inputs with CLIENT. Deploy must be able to render both Jobs without overrides.
    backup_config = None
    if app == "navidrome":
        defaults = yaml.safe_load((ROOT / "ansible/vars/app-defaults/navidrome.yml")
                                  .read_text(encoding="utf-8"))["navidrome_defaults"]
        backup_config = defaults["backup"]

    backup = render(include_vars(tasks, "recovery-backup.yml"), variables)
    restore = render(include_vars(tasks_of(f"ansible/roles/{role_name}/tasks/{spec['restore']}"),
                                  "recovery-restore.yml"), variables)
    if app == "karakeep":
        variables["app_config"]["app"].update({
            "image": "ghcr.io/karakeep-app/karakeep:0.33.2",
            "chrome_image": "ghcr.io/karakeep-app/karakeep-chrome:release",
            "meilisearch_image": "getmeili/meilisearch:v1.41.0",
            "port": 3005,
            "storage": 10,
            "disable_signups": False,
            "db_wal_mode": True,
        })
        manifest = render(manifest, variables)
        documents = list(yaml.safe_load_all(manifest))
        claim = next(d for d in documents if d["kind"] == "PersistentVolumeClaim")
        assert claim["metadata"]["name"] == "src-storage"
        assert "storageClassName" not in claim["spec"]
        assert claim["spec"]["resources"]["requests"]["storage"] == "10Gi"
        deployment = next(d for d in documents if d["kind"] == "Deployment")
        pod = deployment["spec"]["template"]["spec"]
        assert [container["name"] for container in pod["containers"]] == [
            "web", "chrome", "meilisearch"
        ]
        mounts = {container["name"]: container.get("volumeMounts", [])
                  for container in pod["containers"]}
        assert {m["subPath"] for m in mounts["web"]} == {"data"}
        assert {m["subPath"] for m in mounts["meilisearch"]} == {"meilisearch"}
        assert "http://localhost:7700" in str(pod["containers"][0]["env"])
        assert "http://localhost:9222" in str(pod["containers"][0]["env"])
        service = next(d for d in documents if d["kind"] == "Service")
        assert service["spec"]["ports"][0] == {"port": 3005, "targetPort": "web"}
        ingress = next(d for d in documents if d["kind"] == "Ingress")
        assert ingress["spec"]["rules"][0]["host"] == "src.example.test"
    assert [a["name"] for a in backup["archives"]] == spec["archives"], app
    assert [a["name"] for a in restore["archives"]] == spec["archives"], app
    assert backup.get("stop", []) == spec.get("stop", []), app
    for source, target in zip(backup["archives"], restore["archives"]):
        kind = "claim" if "claim" in source else "config_map"
        expected_source = (source[kind] if app == "karakeep"
                           else source[kind].replace("src", "{{ instance }}", 1))
        assert expected_source in manifest, (app, source)
        assert target[kind] == source[kind].replace("src", "dst", 1), (app, target)
    assert bool(backup.get("database")) == bool(spec["engine"]), app
    assert bool(restore.get("database")) == bool(spec["engine"]), app
    assert restore["stop"] == ["dst"], app
    if restore.get("after_restore_tasks"):
        assert Path(restore["after_restore_tasks"]).is_file(), app

    _, cronjob = backup_documents(
        backup["archives"], backup.get("database") or {}, "src",
        backup.get("stop"), backup.get("stop_replicas"), backup_config,
    )
    assert cronjob["metadata"]["name"] == "src-backup"
    for mode in ("plan", "restore"):
        restore_pod(mode, restore["archives"], restore.get("database") or {}, "dst",
                    backup_config)


def app_contracts():
    # A dump lands only in a compatible named database of the same major version.
    contract = task_named(tasks_of("ansible/roles/litellm/tasks/restore-kubernetes.yml"),
                          "Restore | Require matching PostgreSQL state contracts")
    that = " ".join(contract["ansible.builtin.assert"]["that"])
    assert "app_config.app.database.version" in that
    assert "restore_target_config.app.database.version" in that
    contract = task_named(tasks_of("ansible/roles/mixpost/tasks/restore-kubernetes.yml"),
                          "Restore | Require both instances to use the same database name")
    assert "restore_target_config.app.database.name" in contract["ansible.builtin.assert"]["that"]


def push_failures_and_pins(steps):
    archives = [{"name": "data", "claim": "app-data"}]
    config = {"schedule": "0 3 * * *", "retention_days": 14, "client": CLIENT}
    _, cron = backup_documents(archives, steps["mariadb"], stop=["app", "worker"],
                               stop_replicas=3)
    script = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"][0]
    # Run the rendered shell, with no installed Python or PBS client. No network or
    # system files are touched; record all restart PATCHes and notification bodies.
    for failure in ("backup", "prune", "term", "restart", "none"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sources.list.d").mkdir()
            prefix = r'''updates=0
apt_get() {
  if [ "$1" = update ]; then
    updates=$((updates + 1))
    [ "$FAILURE" != "update$updates" ]
  else
    case "$FAILURE" in install*) return 1;; esac
  fi
}
install() { :; }
cat() { printf token; }
python3() { echo UNEXPECTED_PYTHON >> "$CALLS"; return 127; }
curl() {
  case "$*" in
    *application/json-patch+json*)
      printf '%s\n' "$*" >> "$CALLS"
      case "$*" in *deployments/app*) case "$FAILURE" in *restart) return 1;; *) return 0;; esac;; *) return 0;; esac ;;
    *) [ "$FAILURE" != key ] ;;
  esac
}
pbs_client() {
  [ "$FAILURE" != term ] || kill -TERM "$$"
  [ "$FAILURE" != "$1" ]
}
'''
            result = subprocess.run(["/bin/sh", "-c", prefix + script.replace("apt-get", "apt_get").replace(
                "proxmox-backup-client", "pbs_client").replace("/etc/apt", directory)], env={**os.environ,
                    "FAILURE": failure, "CALLS": str(root / "calls"),
                    "NOTIFY_COMMAND": 'printf "%s\\n" "$1 $2" >> "$CALLS"', "PBS_KEY_URL": "key",
                    "PBS_APT_REPO": "repo", "KUBERNETES_SERVICE_HOST": "api.example.test",
                    "POD_NAMESPACE": "app-test", "BACKUP_ID": "app", "RETENTION_DAYS": "14",
                    "PBS_REPOSITORY": "store", "HOME": directory},
                capture_output=True, text=True)
            assert (root / "calls").exists(), (failure, result.returncode, result.stderr)
            calls = (root / "calls").read_text()
            assert "UNEXPECTED_PYTHON" not in calls, (failure, calls)
            assert '"value":3' in calls and '"op":"test"' in calls
            assert "deployments/app" in calls and "deployments/worker" in calls
            assert (result.returncode != 0) == (failure != "none"), (failure, result.returncode, result.stderr)
            assert ("Backup FAILED" in calls) == (failure != "none"), calls
            if failure.endswith("restart"):
                assert "could not restart:  app." in calls, calls

    with patch.dict(os.environ, {"NOTIFY_COMMAND": 'printf "%s|%s|%s" "$1" "$2" "$3"',
                                 "K8S_RECOVERY_DEPLOYMENTS": '["app", "worker"]'}):
        with patch.object(SCALE_SCRIPT.subprocess, "run") as notify:
            SCALE_SCRIPT.notify_restart_failure(RuntimeError("restart rejected"))
            argv = notify.call_args.args[0]
            assert argv[:4] == ["sh", "-c", os.environ["NOTIFY_COMMAND"], "lab-notify"]
            assert "app, worker" in argv[5] and "restart rejected" in argv[5] and argv[6] == "high"

    pins = yaml.safe_load((ROOT / "ansible/vars/pbs-client.yml").read_text())["pbs_client_defaults"]
    for suite in (*pins["suites"], None):
        client = dict(CLIENT)
        if suite is None:
            client.pop("suite")
        else:
            client["suite"] = suite
        config["client"] = client
        expected = CLIENT["image"]
        _, cron = backup_documents(archives, None, backup_config=config)
        assert expected == cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["image"]
        for mode in ("preview", "restore"):
            _, containers = restore_pod(mode, archives, None, backup_config=config)
            for container in containers:
                assert expected == container["image"]
                assert "apt-get" not in container["args"][0]


def main():
    steps = database_steps()
    shared_pair(steps)
    push_failures_and_pins(steps)
    restore_tasks()
    app_contracts()
    for app, spec in APPS.items():
        app_render(app, spec, steps)
    print(f"Kubernetes recovery jobs: the shared pair and {len(APPS)} apps render")


if __name__ == "__main__":
    main()
