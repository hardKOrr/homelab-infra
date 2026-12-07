#!/usr/bin/env python3
"""Keep Redis's native PBS recovery and dedicated LXC removal contract in sync.

Checks: default native LXC deploy, ACL password rotation, `nopass` convergence and `ACL
SAVE` flag preservation, Redis readiness retries, native RDB PBS recovery, the restore swap
inputs with the RDB and ACL staged hook, Deploy's file modes and the target-password ACL
reconciliation, and scoped guest removal.

Guards against: Redis's native PBS recovery or dedicated LXC removal drifting from the shared contract.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from restore_swap_inputs import swap_inputs
from remove_plan import load_playbook


ROOT = Path(__file__).resolve().parents[1]


def read_yaml(path):
    return yaml.safe_load((ROOT / path).read_text())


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


def check_defaults_and_deploy():
    defaults = read_yaml("ansible/vars/app-defaults/redis.yml")["redis_defaults"]
    assert defaults["recovery"]["methods"] == ["native"]
    assert defaults["recovery"]["native"]["backup_playbook"] == "backup-app.yml"
    assert defaults["recovery"]["native"]["restore_playbook"] == "restore-app.yml"
    assert defaults["backup"]["enabled"] is True
    assert defaults["backup"]["application_consistent"] is True
    assert defaults["backup"]["retention_days"] >= 2
    assert defaults["proxmox"]["guest_type"] == "lxc"
    assert defaults["routing"] == {"proxy": "none", "identity": "none"}
    assert "remove" not in defaults

    redis_play = read_yaml("ansible/playbooks/apps/redis.yml")
    assert not any(
        task.get("ansible.builtin.include_vars", {}).get("name") == "homelabinfra_infra"
        and "facts.yml" in str(task)
        for task in tasks_recursive(redis_play)
    )
    # Guest placement and the Deploy hooks: gate/test-database-backend-placement.py and
    # gate/proofs/database-backend/test-database-backend-deploy.py.

    redis_main = read_yaml("ansible/roles/redis/tasks/main.yml")
    install_repo = task_named(redis_main, "Redis | Install the pinned PBS client when this lab declares app backups")
    assert install_repo["ansible.builtin.include_tasks"].endswith("tasks/backup/pbs-client-install.yml")
    assert "backup.enabled" in str(install_repo["when"])
    apt_refresh = task_named(redis_main, "Redis | Refresh apt metadata when stale")
    assert apt_refresh["ansible.builtin.apt"]["cache_valid_time"] >= 3600
    assert apt_refresh["changed_when"] is False
    redis_package = task_named(redis_main, "Redis | Install server")
    assert redis_package["ansible.builtin.apt"]["update_cache"] is False
    # An ACL SAVE keeps users.acl 0600, so the next Deploy leaves its mode alone: the native
    # server's umask drop-in is in place before the package first starts it.
    umask = task_named(redis_main, "Redis | Write new files owner-only")
    assert "UMask=0077" in umask["ansible.builtin.copy"]["content"]
    assert umask["notify"] == "Restart Redis"
    assert redis_main.index(umask) < redis_main.index(redis_package)
    # The native restart goes through tasks/apps/restart.yml, which reloads systemd first,
    # so the umask drop-in applies.
    restart = read_yaml("ansible/roles/redis/handlers/main.yml")[0]
    assert restart["ansible.builtin.include_tasks"].endswith("tasks/apps/restart.yml")
    assert restart["vars"]["restart_runtime"] == "native"

    acl_file = task_named(redis_main, "Redis | Create the ACL file without replacing existing users")
    assert acl_file["ansible.builtin.copy"]["content"] == ""
    assert acl_file["ansible.builtin.copy"]["dest"] == "{{ _redis_acl_path }}"
    assert "path" not in acl_file["ansible.builtin.copy"]
    assert acl_file["ansible.builtin.copy"]["force"] is False
    assert "not _redis_acl_file.stat.exists" in str(acl_file["when"])
    acl_mode = task_named(redis_main, "Redis | Manage the ACL file ownership and mode")
    assert acl_mode["ansible.builtin.file"]["state"] == "file"
    assert acl_mode["ansible.builtin.file"]["mode"] == "0600"
    acl_reconcile = task_named(redis_main, "Redis | Reconcile the default ACL login with Vaultwarden")
    assert acl_reconcile["ansible.builtin.import_tasks"] == "reconcile-default-user.yml"

    template = (ROOT / "ansible/roles/redis/templates/redis.conf.j2").read_text()
    assert "aclfile {{ app_config.app.acl_path" in template
    assert "requirepass" not in template


LAST_HANDLERS = []


def run_default_acl_reconciliation(acl_path, playbook_path, password, docker=False):
    task_path = ROOT / "ansible/roles/redis/tasks/reconcile-default-user.yml"
    playbook = [
        {
            "name": "Exercise Redis default ACL reconciliation",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "_redis_acl_path": str(acl_path),
                "_redis_password": password,
                "redis_docker": docker,
            },
            "tasks": [
                {"name": "Run the role task", "ansible.builtin.import_tasks": str(task_path)}
            ],
            "handlers": [
                {
                    "name": "Restart Redis",
                    "ansible.builtin.debug": {"msg": "Redis restart requested"},
                },
            ],
        }
    ]
    playbook_path.write_text(yaml.safe_dump(playbook, sort_keys=False))
    ansible_playbook = Path(sys.executable).with_name("ansible-playbook")
    assert ansible_playbook.is_file(), "ansible-playbook must be installed beside the gate Python"
    result = subprocess.run(
        [ansible_playbook, "-i", "localhost,", "-c", "local", str(playbook_path)],
        capture_output=True,
        check=False,
        text=True,
    )
    LAST_HANDLERS[:] = re.findall(r"RUNNING HANDLER \[(.+?)\]", result.stdout)
    assert result.returncode == 0, f"Redis ACL reconciliation failed:\n{result.stdout}\n{result.stderr}"
    recap = next(line for line in result.stdout.splitlines() if line.startswith("localhost") and "changed=" in line)
    changed = re.search(r"changed=(\d+)", recap)
    assert changed, f"Ansible recap did not report changes:\n{recap}"
    return int(changed.group(1))


def check_default_acl_reconciliation():
    tasks = read_yaml("ansible/roles/redis/tasks/reconcile-default-user.yml")
    read_acl = task_named(tasks, "Redis | Read the current default ACL rule")
    collect_rules = task_named(tasks, "Redis | Collect default ACL rules")
    assert read_acl["ansible.builtin.slurp"]["src"] == "{{ _redis_acl_path }}"
    assert read_acl["no_log"] is True
    assert collect_rules.get("no_log") is True
    assert "select('match', '^user default(?: |$)')" in str(collect_rules)

    validate_rules = task_named(tasks, "Redis | Require at most one default ACL rule")
    assert "_redis_default_acl_rules | length <= 1" in str(validate_rules)
    assert validate_rules.get("no_log") is not True

    build_rule = task_named(tasks, "Redis | Build the default ACL rule with managed credentials and grants")
    assert "reject('match'" in str(build_rule)
    assert "hash('sha256')" in str(build_rule)
    assert build_rule.get("no_log") == "{{ homelabinfra_no_log | default(true) }}"

    task = task_named(tasks, "Redis | Reconcile the default ACL login with Vaultwarden")
    lineinfile = task["ansible.builtin.lineinfile"]
    assert lineinfile["regexp"] == r"^user default(?: |$)"
    assert lineinfile["line"] == "{{ _redis_default_acl_line }}"
    assert "when" not in task
    # The native restart is notified; on Docker the role's Compose deploy recreates the
    # container from the registered result instead.
    assert task["notify"] == "Restart Redis"
    assert task["register"] == "_redis_acl_written"
    main_tasks = read_yaml("ansible/roles/redis/tasks/main.yml")
    deploy = task_named(main_tasks, "Redis | Deploy the Compose project")
    assert deploy["ansible.builtin.include_tasks"].endswith("tasks/stack/compose-deploy.yml")
    assert "_redis_acl_written.changed" in deploy["vars"]["compose_recreate"]
    assert "_redis_conf_written.changed" in deploy["vars"]["compose_recreate"]
    assert task.get("no_log") == "{{ homelabinfra_no_log | default(true) }}"

    with tempfile.TemporaryDirectory(prefix="redis-acl-reconcile-") as directory:
        acl_path = Path(directory) / "users.acl"
        playbook_path = Path(directory) / "play.yml"
        canary_user = "user canary on #" + ("a" * 64) + " ~* &* +@all"
        acl_path.write_text(f"user default on nopass ~* &* +@all\n{canary_user}\n")

        first_password = "redis-test-password-before-rotation"
        first_changes = run_default_acl_reconciliation(acl_path, playbook_path, first_password)
        first_hash = hashlib.sha256(first_password.encode()).hexdigest()
        acl_lines = acl_path.read_text().splitlines()
        assert f"user default on #{first_hash} ~* &* +@all" in acl_lines
        assert canary_user in acl_lines
        assert "nopass" not in "\n".join(acl_lines)
        assert first_password not in "\n".join(acl_lines)
        assert first_changes == 1

        unchanged = run_default_acl_reconciliation(acl_path, playbook_path, first_password)
        assert unchanged == 0

        # Redis ACL SAVE includes user flags in its canonical output. Reconciliation
        # must leave the serialized rule alone so the next Deploy remains unchanged.
        saved_rule = f"user default on sanitize-payload #{first_hash} ~* &* +@all"
        acl_path.write_text(f"{saved_rule}\n{canary_user}\n")
        after_acl_save = run_default_acl_reconciliation(acl_path, playbook_path, first_password)
        acl_lines = acl_path.read_text().splitlines()
        assert after_acl_save == 0
        assert saved_rule in acl_lines
        assert canary_user in acl_lines

        rotated_password = "redis-test-password-after-rotation"
        rotated_changes = run_default_acl_reconciliation(acl_path, playbook_path, rotated_password)
        rotated_hash = hashlib.sha256(rotated_password.encode()).hexdigest()
        acl_lines = acl_path.read_text().splitlines()
        assert f"user default on sanitize-payload #{rotated_hash} ~* &* +@all" in acl_lines
        assert canary_user in acl_lines
        assert rotated_password not in "\n".join(acl_lines)
        assert rotated_changes == 1

        rotation_repeat = run_default_acl_reconciliation(acl_path, playbook_path, rotated_password)
        assert rotation_repeat == 0
        assert LAST_HANDLERS == []

        # An ACL-only change on Docker reports changed, which the Compose deploy turns into
        # a recreate (the real handler is native-only).
        docker_acl = Path(directory) / "docker-users.acl"
        docker_acl.write_text(f"{canary_user}\n")
        assert run_default_acl_reconciliation(docker_acl, playbook_path, first_password, docker=True) == 1

        empty_acl_path = Path(directory) / "empty-users.acl"
        empty_acl_path.write_text(f"{canary_user}\n")
        empty_acl_changes = run_default_acl_reconciliation(empty_acl_path, playbook_path, first_password)
        empty_acl_lines = empty_acl_path.read_text().splitlines()
        assert f"user default on #{first_hash} ~* &* +@all" in empty_acl_lines
        assert canary_user in empty_acl_lines
        assert empty_acl_changes == 1


def check_backup():
    backup = read_yaml("ansible/roles/redis/tasks/backup.yml")
    export = read_yaml("ansible/roles/redis/tasks/backup-export.yml")
    backup_tasks = list(tasks_recursive(backup)) + list(tasks_recursive(export))

    credentials = task_named(
        list(tasks_recursive(backup)), "Redis backup | Resolve paths and the recovery identity"
    )
    assert "homelabinfra_vault.apps" in str(
        credentials["ansible.builtin.set_fact"]["_redis_backup_password"]
    )
    require_password = task_named(
        list(tasks_recursive(backup)), "Redis backup | Require the backend password in Vaultwarden"
    )
    assert require_password.get("no_log") is not True
    assert "_redis_backup_password" in str(require_password["ansible.builtin.assert"]["that"])

    export_block = task_named(list(tasks_recursive(backup)), "Redis backup | Export and upload the recovery point")
    assert "backup-export.yml" in str(export_block["block"])
    assert "always" in export_block
    assert "_redis_backup_stage.path" in str(export_block["always"])

    pause = task_named(backup_tasks, "Redis backup | Pause write commands while the point is captured")
    pause_argv = pause["ansible.builtin.command"]["argv"]
    pause_index = pause_argv.index("CLIENT")
    assert pause_argv[pause_index:pause_index + 2] == ["CLIENT", "PAUSE"]
    assert pause["ansible.builtin.command"]["argv"][-1] == "WRITE"
    assert pause.get("no_log") in (True, "{{ homelabinfra_no_log | default(true) }}")
    unpause = task_named(backup_tasks, "Redis backup | Resume Redis write commands")
    unpause_argv = unpause["ansible.builtin.command"]["argv"]
    unpause_index = unpause_argv.index("CLIENT")
    assert unpause_argv[unpause_index:unpause_index + 2] == ["CLIENT", "UNPAUSE"]
    assert unpause.get("no_log") in (True, "{{ homelabinfra_no_log | default(true) }}")

    acl_save = task_named(backup_tasks, "Redis backup | Persist the current Redis ACL users")
    acl_mode = task_named(backup_tasks, "Redis backup | Restore the ACL file ownership and mode")
    rdb = task_named(backup_tasks, "Redis backup | Export a consistent RDB through Redis replication")
    acl_copy = task_named(backup_tasks, "Redis backup | Copy the persisted ACL users into the recovery point")
    for task in (pause, acl_save, rdb, unpause):
        assert task["environment"]["REDISCLI_AUTH"] == "{{ _redis_backup_password }}"
    assert acl_save.get("no_log") in (True, "{{ homelabinfra_no_log | default(true) }}")
    assert acl_mode["ansible.builtin.file"]["owner"] == "{{ redis_owner }}"
    assert acl_mode["ansible.builtin.file"]["group"] == "{{ redis_owner }}"
    assert acl_mode["ansible.builtin.file"]["mode"] == "0600"
    assert "--rdb" in rdb["ansible.builtin.command"]["argv"]
    assert rdb.get("no_log") in (True, "{{ homelabinfra_no_log | default(true) }}")
    assert acl_copy["ansible.builtin.copy"]["remote_src"] is True
    assert backup_tasks.index(pause) < backup_tasks.index(acl_save) < backup_tasks.index(acl_mode) < backup_tasks.index(rdb)
    assert backup_tasks.index(rdb) < backup_tasks.index(acl_copy)

    upload = task_named(backup_tasks, "Redis backup | Upload the native export to PBS")
    assert upload["ansible.builtin.include_tasks"].endswith("tasks/backup/pbs-client-backup.yml")
    assert upload["vars"]["pbs_client_runtime"] == "{{ 'docker' if redis_docker | bool else 'native' }}"
    assert upload["vars"]["pbs_client_archives"] == [
        {"name": "data.pxar", "path": "{{ _redis_backup_stage.path }}"}
    ]


# Fake redis-cli: accepts the password in $REDIS_TEST_ROOT/password, records ACL SETUSER's
# new password there, and rewrites the ACL file with mode 0644 on ACL SAVE.
FAKE_REDIS_CLI = """#!/usr/bin/env python3
import os, sys
from pathlib import Path
root = Path(os.environ['REDIS_TEST_ROOT'])
if os.environ.get('REDISCLI_AUTH') != (root / 'password').read_text():
    raise SystemExit(1)
args = sys.argv[sys.argv.index('-p') + 2:]
if args[:4] == ['-x', 'ACL', 'SETUSER', 'default']:
    (root / 'password').write_text(sys.stdin.read().removeprefix('>'))
elif args == ['ACL', 'SAVE']:
    acl = root / 'data/users.acl'
    acl.write_text('user default on\\n')
    acl.chmod(0o644)
"""


def run_hook(hook, root, variables=None):
    tasks = read_yaml(f"ansible/roles/redis/tasks/restore-{hook}.yml")
    for task in tasks:
        if task.get("ansible.builtin.include_tasks") == "validate-rdb.yml":
            task["ansible.builtin.include_tasks"] = str(ROOT / "ansible/roles/redis/tasks/validate-rdb.yml")
        task.pop("no_log", None)
        if "until" in task:
            task["retries"] = 1
            task["delay"] = 0
    playbook = root / "hook.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False,
        "vars": {"recovery_swap_stage": str(root / "stage"),
                 "_redis_restore_data_path": str(root / "data"),
                 "_redis_restore_acl_path": str(root / "data/users.acl"),
                 "_redis_restore_source_password": "source-password",
                 "_redis_restore_target_password": "target-password",
                 "app_config": {"app": {"port": 6379}}} | (variables or {}),
        "tasks": tasks,
    }]))
    env = {"PATH": f"{root / 'bin'}:/usr/bin:/bin", "HOME": str(Path.home()), "ANSIBLE_NOCOLOR": "1",
           "REDIS_TEST_ROOT": str(root)}
    return subprocess.run([Path(sys.executable).with_name("ansible-playbook"),
                           "-i", "localhost,", "-c", "local", str(playbook)],
                          env=env, text=True, capture_output=True, check=False)


def check_restore():
    """Redis supplies its path, owner and checks; gate/test-restore-swap.py proves the swap."""
    swap = swap_inputs("redis", "restore-guest.yml")
    assert swap["recovery_swap_paths"] == [{"path": "{{ _redis_restore_data_path }}",
                                           "owner": "{{ redis_owner }}", "group": "{{ redis_owner }}",
                                           "mode": "0750"}]
    assert swap["recovery_swap_runtime"] == "{{ 'docker' if redis_docker | bool else 'native' }}"
    assert swap["recovery_swap_compose_project"] == "{{ redis_project_dir if redis_docker | bool else '' }}"
    assert swap["recovery_swap_archives"] == ["data.pxar"]
    assert "_redis_restore_service_name" in swap["recovery_swap_stop_services"]
    assert "redis_compose_service" in swap["recovery_swap_stop_services"]
    restore = read_yaml("ansible/roles/redis/tasks/restore-guest.yml")
    names = [task.get("name") for task in restore]
    assert names.index("Redis restore | Refuse an inactive target") < names.index(
        "Redis restore | Preview or replace the data directory")
    restore_credentials = task_named(
        restore, "Redis restore | Resolve paths, credentials and recovery identities"
    )["ansible.builtin.set_fact"]["_redis_restore_target_password"]
    assert "homelabinfra_vault.apps" in str(restore_credentials)
    assert "restore_target | default(instance, true)" in str(restore_credentials)
    verified = read_yaml("ansible/roles/redis/tasks/restore-verified.yml")
    for task in verified:
        if "redis-cli" in str(task):
            assert task.get("no_log") in (True, "{{ homelabinfra_no_log | default(true) }}"), task["name"]

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "bin").mkdir()
        (root / "stage/data").mkdir(parents=True)
        check_rdb = root / "bin/redis-check-rdb"
        check_rdb.write_text("#!/bin/sh\ngrep -q '^REDIS' \"$1\"\n")
        check_rdb.chmod(0o755)
        cli = root / "bin/redis-cli"
        cli.write_text(FAKE_REDIS_CLI)
        cli.chmod(0o755)

        assert run_hook("staged", root).returncode != 0, "a point without dump.rdb must be refused"
        (root / "stage/data/dump.rdb").write_text("not an rdb")
        (root / "stage/data/users.acl").write_text("user default on\n")
        assert run_hook("staged", root).returncode != 0, "an invalid RDB must be refused"
        (root / "stage/data/dump.rdb").write_text("REDIS0011")
        (root / "stage/data/users.acl").write_text("")
        assert run_hook("staged", root).returncode != 0, "an empty ACL file must be refused"
        (root / "stage/data/users.acl").write_text("user default on\n")
        result = run_hook("staged", root)
        assert result.returncode == 0, result.stdout + result.stderr

        # Docker's RDB version can be newer than the host checker. The validator must
        # use the actual running image, without pulling or writing to the staged dump.
        docker = root / "bin/docker"
        docker.write_text("""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
if args == ['inspect', 'redis']:
    print(json.dumps([{'Image': 'sha256:running-image'}]))
else:
    assert args[:11] == ['run', '--rm', '--pull', 'never', '--network', 'none',
                         '--read-only', '--user', '0:0', '--volume', args[10]]
    assert args[11:] == ['--entrypoint', 'redis-check-rdb', 'sha256:running-image', '/recovery/dump.rdb']
    assert args[10].endswith(':/recovery/dump.rdb:ro')
    dump = pathlib.Path(args[10].removesuffix(':/recovery/dump.rdb:ro'))
    sys.exit(0 if dump.read_text().startswith('REDIS') else 1)
""")
        docker.chmod(0o755)
        docker_vars = {"redis_docker": True, "instance": "redis"}
        result = run_hook("staged", root, docker_vars)
        assert result.returncode == 0, result.stdout + result.stderr
        (root / "stage/data/dump.rdb").write_text("corrupt")
        assert run_hook("staged", root, docker_vars).returncode != 0, "Docker must reject a corrupt staged RDB"
        (root / "stage/data/dump.rdb").write_text("REDIS0012")

        (root / "stage/data").rename(root / "data")
        result = run_hook("replaced", root)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "data/users.acl").stat().st_mode & 0o777 == 0o600
        assert (root / "data/dump.rdb").stat().st_mode & 0o777 == 0o640

        # Neither stored password works: the restored data belongs to some other instance.
        (root / "password").write_text("unknown-password")
        assert run_hook("verified", root).returncode != 0
        # The restored ACL file holds the source password; the target password replaces it.
        (root / "password").write_text("source-password")
        result = run_hook("verified", root)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "password").read_text() == "target-password"
        assert (root / "data/users.acl").stat().st_mode & 0o777 == 0o600


def check_remove_scope():
    remove = load_playbook(ROOT / "ansible/playbooks/apps/remove.yml")
    unwire_play = remove[0]
    pre_tasks = list(tasks_recursive(unwire_play["pre_tasks"]))
    explicit_request = task_named(pre_tasks, "Validate the explicit guest destruction request before unwiring")
    ownership = task_named(pre_tasks, "Verify ownership and non-shared tags before unwiring")
    assert "delete_data" in str(explicit_request["ansible.builtin.assert"]["that"])
    assert "_rm_kind in ['native', 'docker']" in str(explicit_request["ansible.builtin.assert"]["that"])
    assert "_rm_destroy_guest_host == instance" in str(explicit_request["ansible.builtin.assert"]["that"])
    assert "_+lab" in str(ownership["ansible.builtin.assert"]["that"])
    assert "in ['lxc', 'qemu']" in str(ownership["ansible.builtin.assert"]["that"])
    assert "proxmox_vmtype" in str(ownership["ansible.builtin.assert"]["that"])
    assert "_.shared" in str(ownership["ansible.builtin.assert"]["that"])
    assert task_named(unwire_play["tasks"], "Unwire reverse proxy") in unwire_play["tasks"]

    destroy = task_named(list(tasks_recursive(remove)), "Destroy the explicitly selected LXC")
    assert destroy["ansible.builtin.include_tasks"] == "../../tasks/proxmox/destroy-owned-lxc.yml"
    assert "_rm_destroy_guest | bool" in str(destroy["when"])
    assert "_rm_delete_data | bool" in str(destroy["when"])
    assert "remove_kind in ['native', 'docker']" in str(destroy["when"])

    destroy_vm = task_named(list(tasks_recursive(remove)), "Destroy the explicitly selected VM")
    assert destroy_vm["ansible.builtin.include_tasks"] == "../../tasks/proxmox/destroy-owned-vm.yml"
    assert "proxmox_vmtype == 'qemu'" in str(destroy_vm["when"])
    vm_destroy_tasks = read_yaml("ansible/tasks/proxmox/destroy-owned-vm.yml")
    vm_live_guard = task_named(vm_destroy_tasks, "Destroy owned VM | Require current lab ownership and matching managed tags")
    assert "_+lab" in str(vm_live_guard["ansible.builtin.assert"]["that"])
    assert "_.shared" in str(vm_live_guard["ansible.builtin.assert"]["that"])
    assert "destroy_vm_instance" in str(vm_live_guard["ansible.builtin.assert"]["that"])
    vm_destroy = task_named(vm_destroy_tasks, "Destroy owned VM | Destroy the stopped guest")
    vm_absent = task_named(vm_destroy_tasks, "Destroy owned VM | Require the VMID to be absent")
    assert vm_destroy["ansible.builtin.command"]["argv"] == [
        "qm", "destroy", "{{ destroy_vm_vmid }}", "--purge", "1"
    ]
    assert vm_destroy_tasks.index(vm_destroy) < vm_destroy_tasks.index(vm_absent)

    destroy_tasks = read_yaml("ansible/tasks/proxmox/destroy-owned-lxc.yml")
    live_guard = task_named(destroy_tasks, "Destroy owned LXC | Require current lab ownership and an unshared guest")
    assert "_+lab" in str(live_guard["ansible.builtin.assert"]["that"])
    assert "_.shared" in str(live_guard["ansible.builtin.assert"]["that"])
    assert "destroy_lxc_instance" in str(live_guard["ansible.builtin.assert"]["that"])
    shutdown = task_named(destroy_tasks, "Destroy owned LXC | Shut down the guest cleanly")
    confirm_stopped = task_named(destroy_tasks, "Destroy owned LXC | Confirm shutdown completed")
    destroy_guest = task_named(destroy_tasks, "Destroy owned LXC | Destroy the stopped guest")
    verify_absent = task_named(destroy_tasks, "Destroy owned LXC | Require the VMID to be absent")
    assert destroy_guest["ansible.builtin.command"]["argv"] == ["pct", "destroy", "{{ destroy_lxc_vmid }}"]
    assert destroy_tasks.index(shutdown) < destroy_tasks.index(confirm_stopped) < destroy_tasks.index(destroy_guest) < destroy_tasks.index(verify_absent)


def check_runtime_guards():
    """Render and execute real runtime checks; Docker sees no Jinja raw tags."""
    executable = Path(sys.executable).with_name("ansible-playbook")
    with tempfile.TemporaryDirectory(prefix="redis-runtime-") as directory:
        root = Path(directory)
        docker = root / "docker"
        docker.write_text("#!/bin/sh\n[ \"$1\" = inspect ] && [ \"$2\" = redis ] && [ \"$#\" = 2 ] || exit 9\nprintf '%s' \"$TEST_INSPECT\"\nexit \"$TEST_RC\"\n")
        docker.chmod(0o755)
        systemctl = root / "systemctl"
        systemctl.write_text("#!/bin/sh\nprintf '%s' \"$TEST_INSPECT\"\nexit \"$TEST_RC\"\n")
        systemctl.chmod(0o755)
        for operation in ("backup", "restore"):
            tasks = read_yaml(f"ansible/roles/redis/tasks/{operation}{"-guest" if operation == "restore" else ""}.yml")
            start = next(i for i, task in enumerate(tasks)
                         if task.get("register") == f"_redis_{operation}_service_state")
            for is_docker, output, rc, passes in (
                (True, json.dumps([{"State": {"Status": "running"}}]), 0, True),
                (True, json.dumps([{"State": {"Status": "exited"}}]), 0, False),
                (True, "", 1, False),
                (False, "active", 0, True),
                (False, "inactive", 3, False),
            ):
                playbook = root / "runtime.yml"
                playbook.write_text(yaml.safe_dump([{
                    "hosts": "localhost", "gather_facts": False,
                    "environment": {"PATH": str(root) + ":" + os.environ["PATH"],
                                    "TEST_INSPECT": output, "TEST_RC": str(rc)},
                    "vars": {"instance": "redis", "redis_docker": is_docker,
                             "restore_overwrite": True,
                             f"_redis_{operation}_service_name": "redis-server"},
                    "tasks": tasks[start:start + 2],
                }]))
                result = subprocess.run(
                    [executable, "-i", "localhost,", "-c", "local", str(playbook)],
                    capture_output=True, text=True, check=False,
                )
                assert (result.returncode == 0) == passes, (
                    operation, is_docker, output, result.stdout, result.stderr)


def check_config_read_guard():
    """Only an absent config may bypass reading the existing password guard."""
    tasks = read_yaml("ansible/roles/redis/tasks/main.yml")
    start = next(i for i, task in enumerate(tasks)
                 if task.get("name") == "Redis | Check for existing managed configuration")
    executable = Path(sys.executable).with_name("ansible-playbook")
    with tempfile.TemporaryDirectory(prefix="redis-config-") as directory:
        root = Path(directory)
        managed = root / "managed.conf"
        managed.write_text("# Managed by homelab-infra\n")
        unreadable = root / "not-a-file"
        unreadable.mkdir()
        for docker in (False, True):
            for path, known, passes in (
                (root / "missing.conf", False, True),
                (managed, False, False),
                (managed, True, True),
                (unreadable, True, False),
            ):
                playbook = root / "config-read.yml"
                playbook.write_text(yaml.safe_dump([{
                    "hosts": "localhost", "gather_facts": False,
                    "vars": {"redis_conf_path": str(path), "instance": "redis",
                             "redis_docker": docker, "_redis_credentials_known": known},
                    "tasks": tasks[start:start + 3],
                }]))
                result = subprocess.run(
                    [executable, "-i", "localhost,", "-c", "local", str(playbook)],
                    capture_output=True, text=True, check=False,
                )
                assert (result.returncode == 0) == passes, (
                    docker, str(path), known, result.stdout, result.stderr)


def main():
    check_defaults_and_deploy()
    check_default_acl_reconciliation()
    check_backup()
    check_runtime_guards()
    check_config_read_guard()
    check_restore()
    check_remove_scope()
    print("Redis: native LXC deploy, ACL and RDB PBS recovery, restore swap inputs and hooks, and scoped removal passed")


if __name__ == "__main__":
    main()
