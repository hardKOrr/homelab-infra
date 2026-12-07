#!/usr/bin/env python3
"""Check Mautic's paired MariaDB/PBS archive, its restore-swap inputs and hooks.

gate/test-restore-swap.py proves the swap, the database dump, load and rollback; the
replaced hook here points the restored local.php at the target's database and URL.

Checks: Mautic's one-archive backup, its restore swap inputs, the staged hook refusing a
point without `local.php` or media, and the replaced hook pointing the restored `local.php`
at the target in a real play, with the same PHP escaping as Deploy.

Guards against: a Mautic restore that accepts a point without local.php or media, or leaves local.php pointing at the source.
"""

import tempfile
from pathlib import Path

import yaml

from restore_swap_inputs import run_hook, swap_inputs

repo = Path(__file__).resolve().parents[1]
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/mautic.yml").read_text())
backup_source = yaml.safe_load((repo / "ansible/roles/mautic/tasks/backup.yml").read_text())
replaced_source = yaml.safe_load((repo / "ansible/roles/mautic/tasks/restore-replaced.yml").read_text())
deploy_source = (yaml.safe_load((repo / "ansible/roles/mautic/tasks/config.yml").read_text())
                 + yaml.safe_load((repo / "ansible/roles/mautic/tasks/credentials.yml").read_text())
                 + yaml.safe_load((repo / "ansible/roles/mautic/tasks/docker.yml").read_text()))
restore_source = yaml.safe_load((repo / "ansible/roles/mautic/tasks/restore-guest.yml").read_text())
compose_template = (repo / "ansible/roles/mautic/templates/docker-compose.yml.j2").read_text()


def tasks_recursive(tasks):
    for task in tasks:
        yield task
        for key in ["block", "rescue", "always"]:
            yield from tasks_recursive(task.get(key, []))


def check_restore_swap():
    swap = swap_inputs("mautic", task_file="restore-guest.yml")
    assert swap["recovery_swap_archives"] == ["data.pxar"]
    assert swap["recovery_swap_paths"] == [{
        "path": "{{ _mautic_restore_data_path }}", "source": "data/mautic",
        "owner": "www-data", "group": "www-data", "mode": "0750"}]
    assert swap["recovery_swap_database"] == {
        "config": "{{ app_config.app.database }}", "dump": "data/database/mautic.sql"}
    assert swap["recovery_swap_pre_restore_backup_id"] == "{{ _mautic_restore_target_backup_id }}"
    assert "app_config.hosting.method" in swap["recovery_swap_runtime"]
    assert "mautic_native_services" in swap["recovery_swap_stop_services"]
    assert "'mautic_web', 'mautic_cron', 'mautic_worker'" in swap["recovery_swap_stop_services"]
    assert swap["recovery_swap_compose_project"] == "{{ mautic_project_dir }}"
    for native, statuses, redirects in [(False, [200, 302], "safe"), (True, [200, 301, 302], "none")]:
        result = run_hook("mautic", "staged", {
            "mautic_native": native,
            "health_status": swap["recovery_swap_health_status"],
            "health_redirects": swap["recovery_swap_health_follow_redirects"],
            "expected_status": statuses, "expected_redirects": redirects,
        }, stub=lambda _tasks: [{"ansible.builtin.assert": {"that": [
            "health_status == expected_status", "health_redirects == expected_redirects"]}}])
        assert result.returncode == 0, result.stdout + result.stderr

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        stage = root / "stage/data/mautic"
        variables = {"recovery_swap_stage": str(root / "stage")}
        (stage / "media/files").mkdir(parents=True)
        (stage / "config").mkdir()
        assert run_hook("mautic", "staged", variables).returncode != 0, "no local.php"
        (stage / "config/local.php").write_text("<?php\n")
        assert run_hook("mautic", "staged", variables).returncode != 0, "no media/images"
        (stage / "media/images").mkdir()
        result = run_hook("mautic", "staged", variables)
        assert result.returncode == 0, result.stdout + result.stderr

        data = root / "data"
        (data / "config").mkdir(parents=True)
        (data / "config/local.php").write_text(
            "<?php\n$parameters = array(\n  'db_host' => 'source-db',\n"
            "  'default_timezone' => 'Pacific/Honolulu',\n);\n")

        template = repo / "ansible/roles/mautic/templates/php-string.j2"

        converge_tasks = yaml.safe_load(
            (repo / "ansible/roles/mautic/tasks/converge-local-php.yml").read_text())

        def inline(tasks):
            # The hook runs alone here: inline the role's converge file with the include's
            # vars, and resolve mail as disabled instead of reading the platform contract.
            out = []
            for task in tasks:
                if task.get("ansible.builtin.include_tasks") == "mail.yml":
                    out.append({"ansible.builtin.set_fact": {"wiring_mail": {"enabled": False}}})
                elif task.get("ansible.builtin.include_tasks") == "converge-local-php.yml":
                    for inner in yaml.safe_load(yaml.safe_dump(converge_tasks)):
                        inner["vars"] = {**task.get("vars", {}), **inner.get("vars", {})}
                        out.append(inner)
                else:
                    out.append(task)
            return out

        def stub(tasks):
            # The play runs as root on the Docker host; the fixture writes as the gate user
            # and reads no lab config.
            tasks = inline(tasks)
            for task in tasks:
                task.pop("no_log", None)
                if "ansible.builtin.include_vars" in task:
                    task["ansible.builtin.include_vars"]["file"] = str(root / "no-lab-config.yml")
                line = task.get("ansible.builtin.lineinfile", {})
                for key in ("owner", "group"):
                    line.pop(key, None)
                if line:
                    line["line"] = line["line"].replace("'php-string.j2'", repr(str(template)))
            return tasks

        hook_variables = {
            "restore_target": "mautic",
            "homelabinfra_infra": {"domain": "example.invalid"},
            "app_config": {"routing": {"subdomain": "crm"}},
            "_mautic_restore_data_path": str(data),
            "_mautic_restore_database_backend": {"host": "db.example.invalid", "port": 3306},
            "_mautic_restore_database_name": "mautic",
            "_mautic_restore_database_user": "mautic",
            "_mautic_restore_database_password": "it's 50% a\\b",
            "mautic_native": False,
        }
        result = run_hook("mautic", "replaced", hook_variables, stub)
        assert result.returncode == 0, result.stdout + result.stderr
        config = (data / "config/local.php").read_text()
        for line in ["'db_host' => 'db.example.invalid',", "'db_port' => '3306',",
                     "'db_password' => 'it\\'s 50%% a\\\\b',",
                     "'site_url' => 'https://crm.example.invalid',",
                     "'mailer_dsn' => 'smtp://localhost:25',",
                     "'default_timezone' => 'Pacific/Honolulu',"]:
            assert line in config, (line, config)
        assert "source-db" not in config and config.rstrip().endswith(");")
        assert (data / "config/local.php").stat().st_mode & 0o777 == 0o640
        assert "\t'db_host' => 'db.example.invalid'," in config
        # Match the app's own serialization: a second converge must not rewrite it.
        repeat = run_hook("mautic", "replaced", hook_variables, stub)
        assert repeat.returncode == 0, repeat.stdout + repeat.stderr
        assert "changed=0" in repeat.stdout and "changed=1" not in repeat.stdout
        assert (data / "config/local.php").read_text() == config


def static_contract():
    config = defaults["mautic_defaults"]
    assert config["hosting"] == {
        "method": "docker", "supported": ["docker-vm", "docker-lxc", "kubernetes", "native-lxc", "native-vm"],
        "impossible": {}}
    assert config["recovery"]["methods"] == ["native"]
    assert config["backup"]["application_consistent"] is True
    for transport in ["EMAIL", "HIT", "FAILED"]:
        assert f"MAUTIC_MESSENGER_DSN_{transport}: doctrine://default" in compose_template

    deploy_tasks = list(tasks_recursive(deploy_source))
    seed_config = next(task for task in deploy_tasks
                       if task.get("name") == "Mautic | Seed configuration on first deploy")
    converge_config = yaml.safe_load(
        (repo / "ansible/roles/mautic/tasks/converge-local-php.yml").read_text())[0]
    for config_task, module in [(seed_config, "ansible.builtin.template"),
                                (converge_config, "ansible.builtin.lineinfile")]:
        assert config_task[module]["owner"] == "www-data"
        assert config_task[module]["group"] == "www-data"
        assert config_task[module]["mode"] == "0640"
    deploy_names = [task.get("name") for task in deploy_tasks]
    # The shared Compose deploy starts only the web service and waits for its health.
    start_web = next(task for task in deploy_tasks
                     if task.get("name") == "Mautic | Deploy the web service")
    verify_runtime = next(task for task in deploy_tasks
                          if task.get("name") == "Mautic | Verify the web runtime can access its configuration")
    start_background = next(task for task in deploy_tasks
                            if task.get("name") == "Mautic | Start background services")
    store_credentials = next(task for task in deploy_tasks
                             if task.get("name") == "Mautic | Store credentials in the canonical Vaultwarden item")
    assert start_web["ansible.builtin.include_tasks"].endswith("tasks/stack/compose-deploy.yml")
    assert start_web["vars"]["compose_services"] == ["mautic_web"]
    assert start_web["vars"]["compose_health"]["status"] == [200, 302]
    assert store_credentials.get("when") == "not ansible_check_mode"
    runtime_check = " ".join(verify_runtime["ansible.builtin.command"]["argv"])
    assert "--user www-data" in runtime_check
    assert "test -r /var/www/html/config/local.php" in runtime_check
    assert "test -w /var/www/html/config/local.php" in runtime_check
    assert start_background["community.docker.docker_compose_v2"]["services"] == [
        "mautic_cron", "mautic_worker"
    ]
    assert deploy_names.index(start_web["name"]) < deploy_names.index(verify_runtime["name"])
    assert deploy_names.index(verify_runtime["name"]) < deploy_names.index(start_background["name"])
    # The first-install converge keys on a fact set before config.yml re-registers the marker,
    # and it runs before cron and the worker first start.
    converge_block = next(task for task in deploy_tasks
                          if task.get("name") == "Mautic | Converge the configuration the installer completed")
    record_now = next(task for task in deploy_tasks
                      if task.get("name") == "Mautic | Record whether this Deploy installed Mautic")
    assert converge_block["when"] == "_mautic_installed_now | bool"
    assert "_mautic_installed_marker" in record_now["ansible.builtin.set_fact"]["_mautic_installed_now"]
    assert deploy_names.index(record_now["name"]) < deploy_names.index(converge_block["name"])
    assert deploy_names.index(converge_block["name"]) < deploy_names.index(start_background["name"])

    assert config["backup"]["client"]["image"] == "buildpack-deps:bookworm-curl"
    upload = next(task for task in tasks_recursive(backup_source)
                  if task.get("ansible.builtin.include_tasks", "").endswith("pbs-client-backup.yml"))
    assert "app_config.hosting.method" in upload["vars"]["pbs_client_runtime"]
    assert "mautic_native_services" in upload["vars"]["pbs_client_stop_services"]
    assert "'mautic_web', 'mautic_cron', 'mautic_worker'" in upload["vars"]["pbs_client_stop_services"]
    assert upload["vars"]["pbs_client_quiesced_hook"] == "{{ role_path }}/tasks/backup-quiesced.yml"
    assert upload["vars"]["pbs_client_keep_daily"] == "", "Mautic keeps only the two newest points"
    assert upload["vars"]["pbs_client_backup_args"] == ["--all-file-systems", "true"]
    assert upload["vars"]["pbs_client_backup_mounts"] == [{
        "path": "{{ _mautic_backup_data_path }}", "target": "{{ _mautic_backup_root }}/mautic"}]
    hook = yaml.safe_load((repo / "ansible/roles/mautic/tasks/backup-quiesced.yml").read_text())
    assert hook[0]["ansible.builtin.include_tasks"] == "../../../tasks/database/dump.yml"
    assert "app_config.hosting.method" in hook[0]["vars"]["database_client_runtime"]
    assert hook[0]["vars"]["database_dump_file"] == "{{ _mautic_backup_root }}/database/mautic.sql"
    assert "mautic_config_file" in str(backup_source)
    assert "mautic_media_files_dir" in str(backup_source)
    assert "mautic_media_images_dir" in str(backup_source)

    # Deploy and Restore App write local.php through one task file, so the restored file
    # gets the same platform-owned keys (mail included) before Mautic starts.
    [restore_config] = [task for task in replaced_source
                        if task.get("ansible.builtin.include_tasks") == "converge-local-php.yml"]
    assert restore_config["vars"]["mautic_converge_installed"] is True
    assert any(task.get("ansible.builtin.include_tasks") == "mail.yml" for task in replaced_source)
    assert not any("ansible.builtin.lineinfile" in task for task in replaced_source)

    assert any(task.get("name") == "Mautic restore | Preview or replace the file tree and database"
               for task in restore_source)


def main():
    static_contract()
    check_restore_swap()
    print("Mautic: one-archive recovery, restore swap inputs and hooks passed")


if __name__ == "__main__":
    main()
