#!/usr/bin/env python3
"""Check PostgreSQL's native PBS contract, its recovery helper and its restore swap inputs.

Checks: native LXC capability, consistent physical PBS backup, manifest and version guards,
the live-cluster check, and the data directory, owner and mode PostgreSQL gives the restore
swap.

Guards against: a physical backup that is inconsistent, a version mismatch restoring, or the swap ignoring owner and mode.
"""

from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import tempfile
import yaml

from restore_swap_inputs import swap_inputs

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "ansible/roles/postgresql"
HELPER_PATH = ROLE / "files/postgresql-recovery.py"
SPEC = spec_from_file_location("postgresql_recovery", HELPER_PATH)
POSTGRESQL_RECOVERY = module_from_spec(SPEC)
SPEC.loader.exec_module(POSTGRESQL_RECOVERY)


def tasks_recursive(value):
    if isinstance(value, list):
        for item in value:
            yield from tasks_recursive(item)
    elif isinstance(value, dict):
        if "name" in value:
            yield value
        for key in ["pre_tasks", "tasks", "block", "rescue", "always"]:
            yield from tasks_recursive(value.get(key, []))


def task_named(tasks, name):
    return next(task for task in tasks if task.get("name") == name)


def task_tree(path):
    return list(tasks_recursive(yaml.safe_load(path.read_text(encoding="utf-8"))))


def write_stub(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def install_command_stubs(directory):
    directory.mkdir()
    capture = directory / "capture"
    capture.mkdir()
    write_stub(
        directory / "pg_verifybackup",
        "printf '%s\\n' \"$*\" >> \"$PG_RECOVERY_TEST_CAPTURE/verify.log\"\n"
        "[ \"${PG_RECOVERY_TEST_VERIFY_FAIL:-0}\" != 1 ] || exit 19\n",
    )
    write_stub(
        directory / "systemctl",
        "printf '%s\\n' \"$*\" >> \"$PG_RECOVERY_TEST_CAPTURE/systemctl.log\"\n",
    )
    write_stub(
        directory / "pg_isready",
        "count=0\n"
        "[ ! -f \"$PG_RECOVERY_TEST_CAPTURE/ready-count\" ] || count=$(cat \"$PG_RECOVERY_TEST_CAPTURE/ready-count\")\n"
        "count=$((count + 1))\n"
        "printf '%s\\n' \"$count\" > \"$PG_RECOVERY_TEST_CAPTURE/ready-count\"\n"
        "[ \"${PG_RECOVERY_TEST_FAIL_FIRST_READY:-0}\" != 1 ] || [ \"$count\" -gt 1 ] || exit 1\n",
    )
    write_stub(
        directory / "runuser",
        "printf '%s\\n' \"$*\" >> \"$PG_RECOVERY_TEST_CAPTURE/runuser.log\"\n"
        "printf '1\\n'\n",
    )
    return capture


def fixture_environment(bin_dir, capture, **variables):
    previous = {"PATH": os.environ.get("PATH"), "PG_RECOVERY_TEST_CAPTURE": os.environ.get("PG_RECOVERY_TEST_CAPTURE")}
    previous.update({key: os.environ.get(key) for key in variables})
    os.environ["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
    os.environ["PG_RECOVERY_TEST_CAPTURE"] = str(capture)
    for key, value in variables.items():
        os.environ[key] = value
    return previous


def restore_environment(previous):
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def bundle(path, version="16"):
    cluster = path / "cluster"
    cluster.mkdir(parents=True)
    (cluster / "PG_VERSION").write_text(version + "\n", encoding="ascii")
    (cluster / "backup_manifest").write_text("fixture manifest\n", encoding="ascii")
    (cluster / "recovery-canary").write_text("selected recovery point\n", encoding="ascii")
    return cluster


def check_contract():
    defaults = yaml.safe_load(
        (ROOT / "ansible/vars/app-defaults/postgresql.yml").read_text(encoding="utf-8")
    )["postgresql_defaults"]
    assert defaults["recovery"]["methods"] == ["native"]
    assert defaults["recovery"]["native"]["backup_playbook"] == "backup-app.yml"
    assert defaults["recovery"]["native"]["restore_playbook"] == "restore-app.yml"
    assert defaults["backup"]["enabled"] is True
    assert defaults["backup"]["application_consistent"] is True
    assert defaults["backup"]["retention_days"] >= 2
    assert defaults["proxmox"]["guest_type"] == "lxc"
    assert defaults["routing"]["proxy"] == "none"
    assert defaults["routing"]["identity"] == "none"

    # Guest placement and the Deploy hooks: gate/test-database-backend-placement.py and
    # gate/proofs/database-backend/test-database-backend-deploy.py.

    main = task_tree(ROLE / "tasks/native.yml")
    pbs_client = task_named(main, "PostgreSQL | Install the pinned PBS client when backups are enabled")
    assert pbs_client["ansible.builtin.include_tasks"].endswith("tasks/backup/pbs-client-install.yml")
    helper = task_named(main, "PostgreSQL | Install the native recovery helper when backups are enabled")
    assert helper["ansible.builtin.include_tasks"] == "install-recovery-helper.yml"
    install = yaml.safe_load((ROLE / "tasks/install-recovery-helper.yml").read_text())[0]
    assert install["ansible.builtin.copy"]["src"] == "postgresql-recovery.py"
    assert install["ansible.builtin.copy"]["mode"] == "0750"
    # Backup and Restore install the helper from their own checkout, never trusting the
    # copy an older Deploy left on the guest.
    for task_file in ("backup.yml", "restore-guest.yml"):
        assert "include_tasks: install-recovery-helper.yml" in (ROLE / "tasks" / task_file).read_text(), task_file
    socket_access = task_named(main, "PostgreSQL | Permit native recovery through the local superuser socket")
    assert socket_access["ansible.builtin.lineinfile"]["line"] == "local replication postgres peer"
    assert socket_access["ansible.builtin.lineinfile"]["insertbefore"] == "BOF"

    backup = task_tree(ROLE / "tasks/backup.yml")
    exporter = task_named(backup, "PostgreSQL backup | Export the full cluster through the local superuser socket")
    export_args = exporter["ansible.builtin.command"]["argv"]
    assert "pg_basebackup" in export_args
    assert "--host=/var/run/postgresql" in export_args
    assert "--username=postgres" in export_args
    assert "--wal-method=stream" in export_args
    assert exporter["become_user"] == "postgres"
    assert task_named(backup, "PostgreSQL backup | Refuse unsupported external tablespaces")
    upload = task_named(backup, "PostgreSQL backup | Upload the physical archive to PBS")
    assert upload["ansible.builtin.include_tasks"].endswith("tasks/backup/pbs-client-backup.yml")
    assert [a["name"] for a in upload["vars"]["pbs_client_archives"]] == ["postgresql.pxar"]
    staging = task_named(backup, "PostgreSQL backup | Create private staging space")
    assert staging["ansible.builtin.tempfile"]["path"] == "/var/tmp"

    restore = task_tree(ROLE / "tasks/restore-guest.yml")
    assert task_named(restore, "PostgreSQL restore | Require the source point to belong to its backup group")
    assert task_named(restore, "PostgreSQL restore | Require the independent existing-target point")
    assert task_named(restore, "PostgreSQL restore | Validate the target cluster identity")
    swap = swap_inputs("postgresql", "restore-guest.yml")
    assert "docker" in swap["recovery_swap_runtime"] and "native" in swap["recovery_swap_runtime"]
    assert swap["recovery_swap_archives"] == ["postgresql.pxar"]
    assert swap["recovery_swap_pre_restore_backup_id"] == "{{ _postgresql_restore_target_backup_id }}"
    [path] = swap["recovery_swap_paths"]
    assert path["source"] == "postgresql/cluster"
    # PostgreSQL refuses a data directory any wider than 0700.
    assert path["mode"] == "0700" and "postgres" in path["owner"] and "postgres" in path["group"]
    assert "postgresql@" in swap["recovery_swap_stop_services"]
    assert "postgresql_compose_service" in swap["recovery_swap_stop_services"]
    assert swap["recovery_swap_compose_project"]
    compose = (ROLE / "templates/docker-compose.yml.j2").read_text(encoding="utf-8")
    assert "hba_file=/etc/postgresql/pg_hba.conf" in compose
    docker_tasks = (ROLE / "tasks/docker.yml").read_text(encoding="utf-8")
    # Debian's verifier needs pg_waldump from the server package, but installing
    # those tools must not create a native cluster competing with Docker.
    docker_tree = task_tree(ROLE / "tasks/docker.yml")
    packages = task_named(docker_tree, "PostgreSQL | Install the host client and Python client")
    assert "postgresql-{{ app_config.app.version }}" in packages["ansible.builtin.apt"]["name"]
    disable_cluster = task_named(docker_tree, "PostgreSQL | Disable automatic native cluster creation")
    assert disable_cluster["ansible.builtin.lineinfile"]["line"] == "create_main_cluster = false"
    assert docker_tasks.index(disable_cluster["name"]) < docker_tasks.index(packages["name"])
    assert "Refuse a second backend on this stack host" in docker_tasks
    assert "Refuse an undeclared pg_hba.conf" in docker_tasks
    # The server's own port names its socket file, so it must follow app.port, not 5432.
    assert "port={{ app_config.app.port }}" in compose
    assert '"{{ app_config.app.port }}:{{ app_config.app.port }}"' in compose and ":5432" not in compose
    assert "unix_socket_directories=/var/run/postgresql,/run/pgsock" in compose and "/var/run/postgresql:/run/pgsock" in compose
    assert "Verify an unrelated host user cannot connect" in docker_tasks
    # Consumers' extensions (pgvector) are baked into the server image, and the shared
    # provisioning skips the host package for a Docker backend.
    assert "pgvector" in (ROLE / "templates/Dockerfile.j2").read_text(encoding="utf-8")
    assert "build:" in compose
    provision = (ROOT / "ansible/tasks/providers/database/postgresql/provision-guest.yml").read_text(encoding="utf-8")
    assert "_database_backend.runtime | default('native') != 'docker'" in provision
    record = (ROOT / "ansible/tasks/database/deploy-record.yml").read_text(encoding="utf-8")
    assert "'runtime': app_config.hosting.method" in record
    assert 'mode: "0750"' in docker_tasks and "d /var/run/postgresql 0750" in docker_tasks
    # An empty data directory is initialized by the first start, so nothing may restart it:
    # the shared Compose deploy starts it once, then Deploy waits for the final server, and
    # no handler restarts the container.
    order = [docker_tasks.index(t) for t in (
        "tasks/stack/compose-deploy.yml", "PostgreSQL | Wait for the final server\n")]
    assert order == sorted(order), "deploy the project, then wait for the final server"
    assert "docker_compose_v2" not in (ROLE / "handlers/main.yml").read_text(encoding="utf-8")
    staged = (ROLE / "tasks/restore-staged.yml").read_text(encoding="utf-8")
    assert "- verify\n" in staged and '"{{ recovery_swap_stage }}/postgresql"' in staged
    verified = (ROLE / "tasks/restore-verified.yml").read_text(encoding="utf-8")
    assert "check-live" in verified


def check_native_verification_and_version_guard():
    with tempfile.TemporaryDirectory(prefix="homelab-postgresql-verify-test.") as temp:
        root = Path(temp)
        bin_dir = root / "bin"
        capture = install_command_stubs(bin_dir)
        previous = fixture_environment(bin_dir, capture)
        try:
            source = root / "source"
            bundle(source)
            POSTGRESQL_RECOVERY.verify_bundle(source, "16")
            assert str(source / "cluster") in (capture / "verify.log").read_text(encoding="utf-8")

            try:
                POSTGRESQL_RECOVERY.verify_bundle(source, "17")
            except POSTGRESQL_RECOVERY.RecoveryError as error:
                assert "major versions do not match" in str(error)
            else:
                raise AssertionError("a cross-major recovery point was allowed")

            original_which = POSTGRESQL_RECOVERY.shutil.which
            original_run_checked = POSTGRESQL_RECOVERY.run_checked
            verify_commands = []

            def record_versioned_verifier(argv, message):
                verify_commands.append(argv)
                return ""

            POSTGRESQL_RECOVERY.shutil.which = lambda _name: None
            POSTGRESQL_RECOVERY.run_checked = record_versioned_verifier
            try:
                POSTGRESQL_RECOVERY.verify_bundle(source, "16")
            finally:
                POSTGRESQL_RECOVERY.shutil.which = original_which
                POSTGRESQL_RECOVERY.run_checked = original_run_checked
            assert verify_commands[0][0] == "/usr/lib/postgresql/16/bin/pg_verifybackup"

            (source / "cluster" / "backup_manifest").unlink()
            try:
                POSTGRESQL_RECOVERY.verify_bundle(source, "16")
            except POSTGRESQL_RECOVERY.RecoveryError as error:
                assert "required PostgreSQL metadata" in str(error)
            else:
                raise AssertionError("an archive without its native manifest was allowed")
        finally:
            restore_environment(previous)


def check_live_cluster():
    with tempfile.TemporaryDirectory(prefix="homelab-postgresql-live-test.") as temp:
        root = Path(temp)
        bin_dir = root / "bin"
        capture = install_command_stubs(bin_dir)
        previous = fixture_environment(bin_dir, capture, PG_RECOVERY_TEST_FAIL_FIRST_READY="1")
        try:
            try:
                POSTGRESQL_RECOVERY.main(["helper", "check-live", "5432"])
            except POSTGRESQL_RECOVERY.RecoveryError as error:
                assert "did not become ready" in str(error)
            else:
                raise AssertionError("a cluster that is not ready passed the live check")
            assert POSTGRESQL_RECOVERY.main(["helper", "check-live", "5432"]) == 0
            assert "--host=/var/run/postgresql" in (capture / "runuser.log").read_text(encoding="utf-8")
            for argv in (["helper", "check-live", "0"], ["helper", "restore", "a", "b", "c", "5432", "16"]):
                try:
                    POSTGRESQL_RECOVERY.main(argv)
                except POSTGRESQL_RECOVERY.RecoveryError as error:
                    assert "usage" in str(error)
                else:
                    raise AssertionError(f"{argv} was accepted")
        finally:
            restore_environment(previous)


def main():
    check_contract()
    check_native_verification_and_version_guard()
    check_live_cluster()
    print("PostgreSQL native recovery contract and helper checks passed.")


if __name__ == "__main__":
    main()
