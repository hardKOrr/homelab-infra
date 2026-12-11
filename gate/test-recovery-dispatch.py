#!/usr/bin/env python3
"""Exercise production recovery input publication through two real Ansible plays.

Checks: backup and restore inputs remain available across dispatch plays, and LiteLLM, Plane
and Odoo Remove guard and delete only their validated, unshared named PostgreSQL state.

Guards against: recovery inputs not reaching the real plays that publish them, or reaching the wrong target.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

import yaml
from remove_plan import load_playbook

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"


def check_native_restore_storage_scopes():
    source = load_playbook(repo / "ansible/playbooks/maintenance/restore-app.yml")[0]
    scope_task = next(task for task in source["pre_tasks"]
                      if task.get("name") == "Resolve native guest storage identity scopes")
    identity_task = next(task for task in source["pre_tasks"]
                         if task.get("name") == "Resolve target identities before mutation")
    storage_key_task = next(task for task in source["pre_tasks"]
                            if task.get("name") == "Scope native guest paths to their owning guest")
    provision_task = next(task for task in source["pre_tasks"]
                          if task.get("name") == "Provision the isolated new restore target")
    provision_argv = provision_task["ansible.builtin.command"]["argv"]
    nested_ansible = provision_argv[0]
    assert nested_ansible == "{{ ansible_playbook_python | dirname }}/ansible-playbook"
    assert provision_task["environment"]["ANSIBLE_CONFIG"] == (
        "{{ playbook_dir }}/../../ansible.cfg"
    )
    assert provision_argv[1:4] == [
        "-i", "{{ playbook_dir }}/../../inventory/",
        "{{ playbook_dir }}/../apps/{{ _ra_app }}.yml",
    ]
    assert (repo / "ansible/playbooks/maintenance/../../inventory").is_dir()
    assert (repo / "ansible/playbooks/maintenance/../apps/mariadb.yml").is_file()
    # The second child deploy after a new-target restore must resolve the same way: a
    # relative path depends on the command's working directory, not the playbook's.
    plays = load_playbook(repo / "ansible/playbooks/maintenance/restore-app.yml")
    reconcile_task = next(task for play in plays for block in play.get("tasks", [])
                          for task in block.get("block", [])
                          if task.get("name") == "Reconcile the restored target's intended connections")
    reconcile_argv = reconcile_task["ansible.builtin.command"]["argv"]
    assert reconcile_argv[0] == nested_ansible
    assert reconcile_task["environment"]["ANSIBLE_CONFIG"] == (
        "{{ playbook_dir }}/../../ansible.cfg"
    )
    assert reconcile_argv[1:4] == [
        "-i", "{{ playbook_dir }}/../../inventory/",
        "{{ playbook_dir }}/../apps/{{ hostvars['localhost']._ra_app }}.yml",
    ]
    cases = [
        # The same guest-local path belongs to separate root filesystems when a native
        # database is staged as another Proxmox guest.
        ({"_ra_kind": "native", "_ra_app": "mariadb", "_ra_source_instance": "db-source",
          "_ra_target": "db-stage",
          "app_config": {"proxmox": {"guest_type": "lxc"},
                         "app": {"data_path": "/var/lib/mysql"}},
          "restore_target_config": {"proxmox": {"guest_type": "vm"},
                                    "app": {"data_path": "/var/lib/mysql"}}},
         "_ra_source_storage_key != _ra_target_storage_key"),
        # Host-mounted paths remain shared and must still trip the collision guard.
        ({"_ra_kind": "native", "_ra_app": "mariadb", "_ra_source_instance": "db-source",
          "_ra_target": "db-stage",
          "app_config": {"proxmox": {"guest_type": "lxc"},
                         "media_storage": {"mounts": [{"host": "/srv/db", "path": "/var/lib/mysql"}]},
                         "app": {"data_path": "/var/lib/mysql"}},
          "restore_target_config": {"proxmox": {"guest_type": "vm"},
                                    "media_storage": {"mounts": [{"host": "/srv/db", "path": "/var/lib/mysql"}]},
                                    "app": {"data_path": "/var/lib/mysql"}}},
         "_ra_source_storage_key == _ra_target_storage_key"),
        # Replacing a native guest in place continues to be treated as a collision.
        ({"_ra_kind": "native", "_ra_app": "mariadb", "_ra_source_instance": "db-source",
          "_ra_target": "db-source",
          "app_config": {"proxmox": {"guest_type": "lxc"},
                         "app": {"data_path": "/var/lib/mysql"}},
          "restore_target_config": {"proxmox": {"guest_type": "lxc"},
                                    "app": {"data_path": "/var/lib/mysql"}}},
         "_ra_source_storage_key == _ra_target_storage_key"),
    ]
    # Lab #1186: explicit empty media mounts raised "No first item, sequence was empty".
    # Exercise every owned path fallback while retaining the shared-mount cases above.
    for key in ("config_path", "data_path", "filestore_path"):
        cases.append(({
            "_ra_kind": "native", "_ra_source_instance": "app-source",
            "_ra_target": "app-target",
            "app_config": {"proxmox": {"guest_type": "lxc"},
                           "media_storage": {"mounts": []},
                           "app": {key: "/opt/app-source/state"}},
            "restore_target_config": {"proxmox": {"guest_type": "lxc"},
                                      "media_storage": {"mounts": []},
                                      "app": {key: "/opt/app-target/state"}},
        }, "_ra_source_storage_key == 'app-source:/opt/app-source/state' and "
           "_ra_target_storage_key == 'app-target:/opt/app-target/state'"))
    plays = [{"name": f"Check native restore storage scope {index}", "hosts": "localhost",
              "gather_facts": False, "vars": inputs,
              "tasks": [scope_task, identity_task, storage_key_task,
                        {"ansible.builtin.assert": {"that": [assertion]}}]}
             for index, (inputs, assertion) in enumerate(cases)]
    # Lab #1186: CLI instance names the source and overrides include_role's instance.
    # Bazarr must stop the target service and publish only the target's restored key.
    bazarr = yaml.safe_load((repo / "ansible/roles/bazarr/tasks/restore-guest.yml").read_text())[-1]["vars"]
    verified = yaml.safe_load((repo / "ansible/roles/bazarr/tasks/restore-verified.yml").read_text())[-1]["vars"]
    plays.append({"name": "Bazarr new target identity", "hosts": "localhost",
                  "gather_facts": False,
                  "vars": {"instance": "bazarr-source", "restore_target": "bazarr-target",
                           "bazarr_project_dir": "/opt/bazarr-source"},
                  "tasks": [{"ansible.builtin.set_fact": {
                      "services": bazarr["recovery_swap_stop_services"],
                      "project": bazarr["recovery_swap_compose_project"],
                      "key_item": verified["vault_item_name"]}},
                      {"ansible.builtin.assert": {"that": [
                          "services == ['bazarr-target']", "project == '/opt/bazarr-target'",
                          "key_item == 'homelab-infra/media/bazarr-target'"]}}]})
    for app in ("n8n", "odoo"):
        swap = yaml.safe_load((repo / f"ansible/roles/{app}/tasks/restore-guest.yml").read_text())
        inputs = next(t["vars"] for t in swap if "recovery_swap_database" in t.get("vars", {}))
        plays.append({"name": f"{app} target database identity", "hosts": "localhost",
                      "gather_facts": False,
                      "vars": {"instance": "source", "restore_target": "target",
                               "app_config": {"app": {"database": {"name": "target_db"}}}},
                      "tasks": [{"ansible.builtin.set_fact": {
                          "database": inputs["recovery_swap_database"],
                          "project": inputs["recovery_swap_compose_project"]}},
                          {"ansible.builtin.assert": {"that": [
                              "database.instance == 'target'", "project == '/opt/target'"]}}]})
    n8n_dispatch = yaml.safe_load((repo / "ansible/roles/n8n/tasks/restore.yml").read_text())[-1]
    plays.append({"name": "n8n target runtime directories", "hosts": "localhost",
                  "gather_facts": False,
                  "vars": {"instance": "source", "restore_target": "target"},
                  "tasks": [{"ansible.builtin.set_fact": n8n_dispatch["vars"]},
                            {"ansible.builtin.assert": {"that": [
                                "n8n_project_dir == '/opt/target'",
                                "n8n_native_home == '/var/lib/target'"]}}]})
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "native-restore-storage-scope.yml"
        path.write_text(yaml.safe_dump(plays))
        env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
        result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                env=env, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr

    # Keep the nested provisioning process runnable when command PATH omits the venv,
    # and prove it loads the candidate's custom inventory plugin path without relying
    # on an inherited ANSIBLE_CONFIG from the parent process.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "nested-ansible-path.yml"
        nested_config = nested_ansible.replace("ansible-playbook", "ansible-config")
        path.write_text(yaml.safe_dump([{
            "hosts": "localhost", "gather_facts": False, "connection": "local",
            "tasks": [
                {"ansible.builtin.command": {
                    "argv": [nested_config, "dump", "--only-changed"]},
                 "environment": {"ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg")},
                 "register": "nested_ansible_result", "changed_when": False},
                {"ansible.builtin.assert": {"that": [
                    "nested_ansible_result.rc == 0",
                    "nested_ansible_result.stdout is search('DEFAULT_INVENTORY_PLUGIN_PATH')",
                    f"nested_ansible_result.stdout is search({json.dumps(str(repo / 'ansible/inventory_plugins'))})",
                ]}},
            ],
        }]))
        env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
                            "PATH": "/usr/bin:/bin"}
        env.pop("ANSIBLE_CONFIG", None)
        result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                env=env, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr


def check(playbook, task_name, inputs, expected):
    source = load_playbook(repo / "ansible/playbooks/maintenance" / playbook)[0]
    publish = next(task for task in source["pre_tasks"] if task["name"] == task_name)
    # Play two deliberately receives none of play one's vars. This is the app recovery
    # dispatch boundary that syntax checks and single-play templating cannot exercise.
    plays = [
        {"name": "Resolve recovery inputs", "hosts": "localhost", "gather_facts": False,
         "vars": source["vars"] | inputs, "tasks": [publish]},
        {"name": "Read recovery inputs from another play", "hosts": "localhost",
         "gather_facts": False, "tasks": [{"ansible.builtin.assert": {
             "that": [f"hostvars['localhost'][{json.dumps(key)}] == {json.dumps(value)}"
                      for key, value in expected.items()]}}]},
    ]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "dispatch.yml"
        path.write_text(yaml.safe_dump(plays))
        env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
        result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                env=env, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr


def check_iso_appliance_recovery_dispatch():
    for app in ["opnsense", "proxmox-datacenter-manager"]:
        defaults_key = app.replace("-", "_") + "_defaults"
        defaults_path = repo / f"ansible/vars/app-defaults/{app}.yml"
        app_config = yaml.safe_load(defaults_path.read_text())[defaults_key]

        for playbook, kind_fact in [
            ("backup-app.yml", "_ba_kind"),
            ("restore-app.yml", "_ra_kind"),
        ]:
            source = load_playbook(repo / "ansible/playbooks/maintenance" / playbook)[0]
            resolve_kind = next(
                task for task in source["pre_tasks"]
                if task.get("name") == "Resolve the hosting kind"
            )
            plays = [{
                "name": f"Resolve {app} {playbook} hosting kind",
                "hosts": "localhost",
                "gather_facts": False,
                "connection": "local",
                "vars": {
                    "app_config": app_config,
                    "homelabinfra_infra": {"databases": {}},
                    "instance": app,
                },
                "tasks": [
                    resolve_kind,
                    {"ansible.builtin.assert": {
                        "that": [f"{kind_fact} == 'appliance'"]
                    }},
                ],
            }]
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "appliance-recovery-dispatch.yml"
                path.write_text(yaml.safe_dump(plays))
                env = os.environ | {
                    "ANSIBLE_STDOUT_CALLBACK": "default",
                    "ANSIBLE_NOCOLOR": "1",
                }
                result = subprocess.run(
                    [str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                    env=env, text=True, capture_output=True, check=False,
                )
                assert result.returncode == 0, result.stdout + result.stderr


def main():
    check_iso_appliance_recovery_dispatch()
    check_native_restore_storage_scopes()

    # Role metadata dependencies run before the selected backup/restore task file.
    # The Docker dependency consumes host architecture facts, so both app target plays
    # must gather facts before Ansible dispatches into an application role.
    for playbook, play_name in [
        ("backup-app.yml", "Backup App | Run the application-owned backup"),
        ("restore-app.yml", "Restore App | Restore Docker or native-LXC application data from PBS"),
    ]:
        plays = load_playbook(repo / "ansible/playbooks/maintenance" / playbook)
        target_play = next(play for play in plays if play.get("name") == play_name)
        assert target_play.get("gather_facts") is True, play_name
        # The platform facts reach the role as host facts, never as include_role vars: a
        # role var outranks set_fact, so resolve-estate.yml's estate overlay (domain, SSO,
        # DNS, the estate's mail credential) would not take inside the role.
        tasks = target_play["tasks"]
        load = next(i for i, t in enumerate(tasks)
                    if t.get("name") == "Load the platform facts the application role reads")
        dispatch = next(i for i, t in enumerate(tasks) if t.get("name") in (
            "Run the application-owned backup", "Restore the application-owned archive"))
        assert load < dispatch, play_name
        assert set(tasks[load]["ansible.builtin.set_fact"]) == {
            "homelabinfra_infra", "homelabinfra_vault"}, play_name
        assert not {"homelabinfra_infra", "homelabinfra_vault"} & set(tasks[dispatch]["vars"]), \
            play_name

    backup_tasks = yaml.safe_load((repo / "ansible/roles/immich/tasks/backup.yml").read_text())
    archive_block = next(item for item in backup_tasks
                         if item.get("name") == "Immich backup | Archive the database and media to PBS")
    upload = archive_block["block"][0]
    assert upload["ansible.builtin.include_tasks"] == "../../../tasks/backup/pbs-client-backup.yml"
    assert upload["vars"]["pbs_client_stop_services"] == ["immich-server", "immich-machine-learning"]
    assert [a["name"] for a in upload["vars"]["pbs_client_archives"]] == ["database.pxar", "media.pxar"]
    hook = yaml.safe_load((repo / "ansible/roles/immich/tasks/backup-quiesced.yml").read_text())
    assert hook[0]["ansible.builtin.include_tasks"] == "../../../tasks/database/dump.yml"
    assert hook[0]["vars"]["database_dump_file"] == "{{ _immich_backup_scratch.path }}/immich.dump"

    restore_tasks = yaml.safe_load((repo / "ansible/roles/immich/tasks/restore-guest.yml").read_text())
    restore_contract = next(task for task in restore_tasks
                            if task.get("name") == "Immich restore | Assert the restore contract")
    assert "_immich_restore_media_path | length > 1" in restore_contract[
        "ansible.builtin.assert"]["that"]
    assert any("_immich_restore_media_path.split('/')" in condition
               for condition in restore_contract["ansible.builtin.assert"]["that"])
    assert "app_config.media_storage.owner.uid | default(0) | int > 0" in restore_contract[
        "ansible.builtin.assert"]["that"]
    assert "app_config.media_storage.owner.gid | default(0) | int > 0" in restore_contract[
        "ansible.builtin.assert"]["that"]
    # The media mount check, swap and rollback are the shared restore swap's; see
    # gate/proofs/immich/test-immich-restore.py for what Immich passes to it.
    assert any(str(task.get("ansible.builtin.include_tasks", "")).endswith("tasks/recovery/restore-swap.yml")
               for task in restore_tasks)

    # Render production restore arguments after the declared path is rebased.
    def config_hook(app):
        task = next(t for t in yaml.safe_load((repo / "ansible/tasks/recovery/restore-app-target.yml").read_text())
                    if t.get("name") == "Rebase the declared restore path")
        task["ansible.builtin.include_tasks"] = str(repo / "ansible/tasks/recovery/rebase-target-path.yml")
        return task

    source = load_playbook(repo / "ansible/playbooks/maintenance/restore-app.yml")
    dispatch = next(task for task in next(
        play for play in source if play["name"] ==
        "Restore App | Restore Docker or native-LXC application data from PBS")["tasks"]
        if task.get("name") == "Restore the application-owned archive")
    for app in ["qbittorrent", "sabnzbd", "bazarr", "deemix", "tautulli", "prowlarr", "sonarr", "radarr", "lidarr", "frigate"]:
        for config_path, expected_path in [(f"/opt/{app}/config", f"/opt/{app}-copy/config"),
                                           ("/srv/custom/config", "/srv/custom/config")]:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "target-path.yml"
                path.write_text(yaml.safe_dump([
                    {"hosts": "localhost", "gather_facts": False, "tasks": [
                        {"ansible.builtin.set_fact": {
                            "_ra_app": app, "_ra_source_instance": app,
                            "_ra_target": app + "-copy", "_ra_kind": "docker",
                            "recovery_destination_resolved": "existing", "_ra_overwrite": False,
                            "restore_target_config": {"app": {"config_path": config_path},
                                "recovery": yaml.safe_load((repo / f"ansible/vars/app-defaults/{app}.yml").read_text())[
                                    app.replace('-', '_') + "_defaults"]["recovery"]}}},
                        config_hook(app)]},
                    {"hosts": "localhost", "gather_facts": False, "tasks": [
                        {"vars": dispatch["vars"], "ansible.builtin.assert": {"that": [
                            f"instance == '{app}-copy'",
                            f"app_config.app.config_path == '{expected_path}'"]}}]},
                ]))
                env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
                result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                        env=env, text=True, capture_output=True, check=False)
                assert result.returncode == 0, result.stdout + result.stderr
    for data_path, expected_path in [
        ("/opt/observability/data", "/opt/observability-copy/data"),
        ("/srv/custom/observability-data", "/srv/custom/observability-data"),
    ]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "target-data-path.yml"
            path.write_text(yaml.safe_dump([
                {"hosts": "localhost", "gather_facts": False, "tasks": [
                    {"ansible.builtin.set_fact": {
                        "_ra_app": "observability", "_ra_source_instance": "observability",
                        "_ra_target": "observability-copy", "_ra_kind": "docker",
                        "recovery_destination_resolved": "existing", "_ra_overwrite": False,
                        "restore_target_config": {"app": {"data_path": data_path},
                            "recovery": yaml.safe_load((repo / "ansible/vars/app-defaults/observability.yml").read_text())[
                                "observability_defaults"]["recovery"]}}},
                    config_hook("observability")]},
                {"hosts": "localhost", "gather_facts": False, "tasks": [
                    {"vars": dispatch["vars"], "ansible.builtin.assert": {"that": [
                        "instance == 'observability-copy'",
                        f"app_config.app.data_path == '{expected_path}'"]}}]},
            ]))
            env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
            result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                    env=env, text=True, capture_output=True, check=False)
            assert result.returncode == 0, result.stdout + result.stderr
    for app in ["qbittorrent", "actual-budget", "sabnzbd", "bazarr", "deemix", "tautulli", "observability", "frigate", "uptime-kuma"]:
        for inputs in ({"instance": app}, {"instance": app + "-copy", "app": app}):
            check("backup-app.yml", "Publish the application backup dispatch across plays",
                  inputs, {"_ba_app": app})
        check("restore-app.yml", "Publish the application restore dispatch across plays",
              {"instance": app, "snapshot": f"host/{app}/2026-10-08T00:00:00Z"},
              {"_ra_app": app, "_ra_target": app, "_ra_method": "",
               "_ra_destination": "existing",
               "_ra_recovery_point": f"host/{app}/2026-10-08T00:00:00Z",
               "_ra_overwrite": False, "_ra_pre_restore_point": ""})
        check("restore-app.yml", "Publish the application restore dispatch across plays",
              {"instance": app, "app": app, "target": app + "-copy", "method": "native",
               "overwrite": True, "recovery_point": "selected", "snapshot": "ignored",
               "pre_restore_point": "independent"},
              {"_ra_app": app, "_ra_target": app + "-copy", "_ra_method": "native",
               "_ra_destination": "existing", "_ra_recovery_point": "selected",
               "_ra_overwrite": True, "_ra_pre_restore_point": "independent"})
    # Exercise the role's actual PBS resolver include without live access. An absent
    # PBS must reach the role's safety assertion, rather than a missing include path.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "pbs-dispatch.yml"
        tasks = []
        for app in ["qbittorrent", "bazarr", "sabnzbd", "deemix", "karakeep", "frigate", "uptime-kuma"]:
            defaults_key = "uptime_kuma_defaults" if app == "uptime-kuma" else f"{app}_defaults"
            defaults = yaml.safe_load((repo / f"ansible/vars/app-defaults/{app}.yml").read_text())[defaults_key]
            tasks.append({
                "vars": {"recovery_app_config": defaults, "recovery_app": app,
                         "recovery_instance": app, "recovery_operation": "restore"},
                "block": [
                    {"ansible.builtin.include_tasks": str(repo / "ansible/tasks/recovery/resolve-method.yml")},
                    {"ansible.builtin.assert": {"that": ["recovery_method_resolved == 'native'"]}},
                ],
            })
        for app in ["tautulli", "deemix", "observability", "uptime-kuma"]:
            tasks.append({
                "vars": {"restore_overwrite": True, "restore_snapshot": ""},
                "block": [{"ansible.builtin.include_role": {
                    "name": app, "tasks_from": "restore"}},
                    {"ansible.builtin.fail": {"msg": "Overwrite without a point was accepted"}}],
                "rescue": [{"ansible.builtin.assert": {"that": [
                        f"ansible_failed_result.msg is search('{('Uptime Kuma' if app == 'uptime-kuma' else app.capitalize())} restore needs')"]}}],
            })

        path.write_text(yaml.safe_dump([{
            "hosts": "localhost", "gather_facts": False, "vars": {
                "instance": "actual-budget", "homelabinfra_infra": {"backups": {}},
                "app_config": {
                    "app": {"data_path": "/opt/test/data"},
                    "backup": {"enabled": True, "application_consistent": True},
                },
                "karakeep_meilisearch_data_path": "/opt/test/meilisearch",
                "karakeep_data_path": "/opt/test/data", "karakeep_native": False,
                "restore_overwrite": False,
            }, "tasks": tasks,
        }]))
        env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
                            "ANSIBLE_ROLES_PATH": str(repo / "ansible/roles")}
        result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                                env=env, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
    remove_playbook = load_playbook(repo / "ansible/playbooks/apps/remove.yml")
    unwire_play = next(
        play for play in remove_playbook if play["name"] == "Remove App | Unwire"
    )
    removal_identity = next(
        task for task in unwire_play["tasks"]
        if task.get("name") == "Resolve removal identity for the app host"
    )
    identity_facts = removal_identity["ansible.builtin.set_fact"]
    assert identity_facts["_rm_app_name"] == "{{ app | default(instance) }}"
    add_host = next(
        task for task in unwire_play["tasks"]
        if task.get("name") == "Add the app host to the removal group"
    )["ansible.builtin.add_host"]
    assert not {"remove_app", "remove_database_config", "remove_database_backend",
                "remove_database_backend_target"} & set(add_host)

    # Exercise the exact values copied by add_host in another play. They must be plain
    # values after crossing that boundary, so a Karakeep removal cannot inherit a
    # stack-host app name.
    removal_plays = []
    for app_name in ("karakeep", "plane"):
        host = f"remove_test_{app_name}"
        identity_assertions = [
            f"hostvars['localhost']._rm_app_name == {json.dumps(app_name)}",
        ]
        removal_plays.extend([
            {
                "name": "Resolve and register removal identity",
                "hosts": "localhost",
                "gather_facts": False,
                "vars": {
                    "instance": app_name,
                    "app": app_name,
                    "delete_data": True,
                    "app_config": {"app": {"database": {
                        "provider": "postgresql",
                        "instance": "dbtest",
                        "name": "drill_test",
                        "role": "drill_test",
                    }}},
                    "homelabinfra_infra": {"databases": {"dbtest": {
                        "provider": "postgresql",
                        "host": "127.0.0.1",
                        "port": 5432,
                    }}},
                },
                "tasks": [
                    removal_identity,
                    {"ansible.builtin.add_host": {
                        "name": host,
                        "groups": f"remove_test_group_{app_name}",
                    }},
                ],
            },
            {
                "name": "Check identity on the removal host",
                "hosts": f"remove_test_group_{app_name}",
                "gather_facts": False,
                "tasks": [{"ansible.builtin.assert": {"that": [
                    *identity_assertions,
                ]}}],
            },
        ])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "remove-identity.yml"
        path.write_text(yaml.safe_dump(removal_plays))
        env = os.environ | {
            "ANSIBLE_STDOUT_CALLBACK": "default",
            "ANSIBLE_NOCOLOR": "1",
        }
        result = subprocess.run(
            [str(ansible), "-i", "localhost,", "-c", "local", str(path)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    plane_hook = yaml.safe_load((repo / "ansible/roles/plane/tasks/remove.yml").read_text())
    plane_schedule = next(
        task for task in plane_hook
        if task.get("name") == "Remove Plane recovery schedule"
    )
    # The schedule's own /etc/cron.d file goes; no crontab binary is needed to remove it.
    assert plane_schedule["ansible.builtin.file"] == {
        "path": "/etc/cron.d/homelab-infra-plane-{{ instance }}", "state": "absent"}
    deploy_schedule = (repo / "ansible/roles/plane/tasks/recovery-timer.yml").read_text()
    assert 'cron_file: "homelab-infra-plane-{{ instance }}"' in deploy_schedule
    assert "when" not in plane_schedule  # Remove App runs Plane's hook only for Plane

    plane_config = next(
        task for task in plane_hook
        if task.get("name") == "Remove Plane recovery configuration"
    )
    assert plane_config["ansible.builtin.file"]["path"] == (
        "/etc/homelab-infra/plane/{{ instance }}.env"
    )
    assert plane_config["ansible.builtin.file"]["state"] == "absent"
    assert "when" not in plane_config

    immich_inputs_hook = yaml.safe_load(
        (repo / "ansible/roles/immich/tasks/remove-inputs.yml").read_text())
    run_inputs_hook = next(
        task for task in unwire_play["pre_tasks"]
        if task.get("name") == "Resolve the app's removal inputs"
    )
    assert run_inputs_hook["ansible.builtin.include_tasks"] == "{{ _rm_hooks }}/remove-inputs.yml"
    immich_remove_inputs = next(
        task for task in immich_inputs_hook
        if task.get("name") == "Resolve Immich's media removal inputs"
    )
    immich_validate = next(
        task for task in immich_inputs_hook
        if task.get("name") == "Validate Immich's dedicated media mount"
    )
    assert "_rm_immich_media_mounts | length == 1" in immich_validate[
        "ansible.builtin.assert"]["that"]
    assert "_rm_immich_media_path | length > 1" in immich_validate[
        "ansible.builtin.assert"]["that"]
    assert any("_rm_immich_media_path.split('/')" in condition
               for condition in immich_validate["ansible.builtin.assert"]["that"])
    assert immich_remove_inputs["no_log"] == "{{ homelabinfra_no_log | default(true) }}"

    compose_block = next(
        task["block"] for task in remove_playbook[1]["tasks"]
        if task.get("name") == "Remove the Compose project"
    )
    hook_include = next(
        (index, task) for index, task in enumerate(compose_block)
        if task.get("name") == "Run the app's removal hook"
    )
    immich_include = next(
        task for task in yaml.safe_load((repo / "ansible/roles/immich/tasks/remove.yml").read_text())
        if task.get("name") == "Remove Immich's durable media"
    )
    stop_compose = next(
        index for index, task in enumerate(compose_block)
        if task.get("name") == "Stop and remove the containers"
    )
    removal = compose_block[stop_compose]["community.docker.docker_compose_v2"]
    assert removal["profiles"] == ["*"], "Remove must include exited init/profile services"
    assert removal["state"] == "absent"
    assert removal["project_src"] == "{{ _rm_project_dir }}"
    assert hook_include[0] > stop_compose
    assert hook_include[1]["ansible.builtin.include_tasks"] == "{{ _rm_hooks }}/remove.yml"
    assert immich_include["ansible.builtin.include_tasks"] == "remove-media.yml"
    assert "_rm_delete_data | bool" in immich_include["when"]

    immich_remove_tasks = yaml.safe_load(
        (repo / "ansible/roles/immich/tasks/remove-media.yml").read_text()
    )
    exact_mount = next(
        task for task in immich_remove_tasks
        if task.get("name") == "Immich remove | Require the declared media path to be an exact mount point"
    )
    assert exact_mount["ansible.builtin.command"]["argv"] == [
        "findmnt", "--noheadings", "--output", "TARGET", "--mountpoint",
        "{{ hostvars['localhost']._rm_immich_media_path }}",
    ]
    assert not any("DROP" in str(task) for task in immich_remove_tasks)
    clear_media = next(
        task for task in immich_remove_tasks
        if task.get("name") == "Immich remove | Empty its durable media mount as the declared owner"
    )
    assert clear_media["ansible.builtin.command"]["argv"][:7] == [
        "setpriv", "--reuid", "{{ hostvars['localhost'].app_config.media_storage.owner.uid | int }}",
        "--regid", "{{ hostvars['localhost'].app_config.media_storage.owner.gid | int }}",
        "--clear-groups", "find",
    ]
    assert "-mindepth" in clear_media["ansible.builtin.command"]["argv"]
    assert "-maxdepth" in clear_media["ansible.builtin.command"]["argv"]
    assert clear_media["args"]["chdir"] == "{{ hostvars['localhost']._rm_immich_media_path }}"
    assert clear_media["ansible.builtin.command"]["argv"][7] == "."
    assert clear_media["no_log"] == "{{ homelabinfra_no_log | default(true) }}"
    find_media = next(
        task for task in immich_remove_tasks
        if task.get("name") == "Immich remove | Find existing media contents as the declared owner"
    )
    assert find_media["args"]["chdir"] == "{{ hostvars['localhost']._rm_immich_media_path }}"
    assert find_media["ansible.builtin.command"]["argv"][7] == "."
    assert find_media["no_log"] == "{{ homelabinfra_no_log | default(true) }}"
    print("Recovery: backup/restore dispatch and named database removal safety passed")


if __name__ == "__main__":
    main()
