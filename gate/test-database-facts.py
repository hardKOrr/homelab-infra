#!/usr/bin/env python3
"""Check database facts and provisioning contracts remain safe and resolvable.

Checks: generated database registry cleanup, PostgreSQL privilege/extension setup and
delete/redeploy cluster lifecycle.

Guards against: an unsafe or unresolvable database registry entry or provisioning step.
"""

import os
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from remove_plan import load_playbook

ROOT = Path(__file__).resolve().parents[1]
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")


def render(expression, variables):
    return Templar(loader=DataLoader(), variables=variables).template(expression)


def condition_result(expression, variables):
    return render("{{ (%s) }}" % expression, variables)


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def pg_tasks_file():
    return yaml.safe_load(read("ansible/tasks/providers/database/postgresql/provision-guest.yml"))


def task_named(tasks, name):
    def walk(items):
        for task in items:
            yield task
            yield from walk(task.get("block", []))

    return next(task for task in walk(tasks) if task.get("name") == name)


def backend_record(engine, instance, method, app):
    """Render the databases entry a converted backend's deploy-record hook writes."""
    hook = yaml.safe_load(read(f"ansible/roles/{engine}/tasks/deploy-record.yml"))[0]
    assert hook["ansible.builtin.include_tasks"].endswith("tasks/database/deploy-record.yml")
    shared = yaml.safe_load(read("ansible/tasks/database/deploy-record.yml"))[0]
    assert shared["ansible.builtin.include_tasks"].endswith("bootstrap/write-generated-facts.yml")
    assert shared["vars"]["generated_facts_service"] == "databases"
    variables = {
        "app": engine,
        "instance": instance,
        "app_config": {"hosting": {"method": method}, "app": app},
        "groups": {f"deploy_{instance}": ["guest"]},
        "hostvars": {"guest": {"ansible_host": "192.0.2.41"}},
        "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.10"}},
    }
    variables["_database_record_k8s"] = render(shared["vars"]["_database_record_k8s"], variables)
    fields = hook.get("vars", {}).get("database_record_fields")
    if fields:
        variables["database_record_fields"] = render(fields, variables)
    return render(shared["vars"]["generated_facts_data"], variables)


def database_producers_resolve_instance_keys():
    # Converted backends: guest and Kubernetes entries from the shared deploy-record hook.
    # A guest entry clears a Kubernetes marker an earlier Deploy left; runtime is the method.
    sql = {"port": 3306, "client_hosts": ["192.0.2.0/24"]}
    for engine, app, extra in (
        ("postgresql", {"port": 5432, "version": "16"}, {"version": "16"}),
        ("redis", {"port": 6379}, {}),
        ("mariadb", sql, {"client_hosts": ["192.0.2.0/24"]}),
        ("mysql", sql, {"client_hosts": ["192.0.2.0/24"]}),
    ):
        base = {"provider": engine, "port": app["port"], **extra}
        guest = backend_record(engine, f"{engine}-app", "native", app)
        assert guest == {f"{engine}-app": {
            **base, "host": "192.0.2.41", "runtime": "native", "kubernetes": ""}}, guest
        docker = backend_record(engine, f"{engine}-app", "docker", app)
        assert docker[f"{engine}-app"]["runtime"] == "docker", docker
        cluster = backend_record(engine, f"{engine}-app", "kubernetes", app)
        assert cluster == {f"{engine}-app": {
            **base, "host": "192.0.2.10", "runtime": "kubernetes",
            "kubernetes": {"namespace": f"app-{engine}-app"}}}, cluster

    influx = backend_record("influxdb", "influxdb-app", "native", {"port": 8086})
    assert influx == {"influxdb-app": {
        "provider": "influxdb", "host": "192.0.2.41", "port": 8086,
        "runtime": "native", "kubernetes": ""}}, influx


def database_vault_upsert_skips_check_mode():
    tasks = yaml.safe_load(read("ansible/tasks/database/provision.yml"))
    pg_tasks = pg_tasks_file()
    upsert = task_named(tasks, "Database | Store application connection fields in Vaultwarden")
    assert upsert.get("when") == "not ansible_check_mode"


def database_writer_removes_unresolved_keys_and_preserves_other_estates():
    writer = yaml.safe_load(read("ansible/tasks/bootstrap/write-generated-facts.yml"))
    tasks = writer
    file_task = task_named(
        tasks, "Generated facts | Remove unresolved database instance keys from file registry"
    )
    expression = file_task["ansible.builtin.set_fact"]["_gf_existing_facts"]

    default_facts = {
        "domain": "example.test",
        "databases": {
            "{{ instance }}": {"provider": "redis"},
            "postgresql-keep": {"provider": "postgresql"},
            "redis_keep.1": {"provider": "redis"},
            "invalid/name": {"provider": "mysql"},
        },
        "estates": {"foxglove": {"databases": {"mysql-keep": {"provider": "mysql"}}}},
    }
    expected_default = {
        **default_facts,
        "databases": {
            "postgresql-keep": {"provider": "postgresql"},
            "redis_keep.1": {"provider": "redis"},
        },
    }
    actual_default = render(
        expression,
        {"_gf_existing_facts": default_facts, "_generated_facts_estate": ""},
    )
    assert actual_default == expected_default, actual_default

    estate_facts = {
        "databases": {"postgresql-default": {"provider": "postgresql"}},
        "estates": {
            "foxglove": {
                "domain": "foxglove.example.test",
                "databases": {
                    "{{ instance }}": {"provider": "redis"},
                    "redis-keep": {"provider": "redis"},
                },
            },
            "other": {"databases": {"mysql-other": {"provider": "mysql"}}},
        },
    }
    actual_estate = render(
        expression,
        {"_gf_existing_facts": estate_facts, "_generated_facts_estate": "foxglove"},
    )
    expected_estate = {
        **estate_facts,
        "estates": {
            "foxglove": {
                "domain": "foxglove.example.test",
                "databases": {"redis-keep": {"provider": "redis"}},
            },
            "other": {"databases": {"mysql-other": {"provider": "mysql"}}},
        },
    }
    assert actual_estate == expected_estate, actual_estate

    memory_task = task_named(
        tasks, "Generated facts | Remove unresolved database instance keys from memory registry"
    )
    memory_task_vars = memory_task["vars"]
    roots = {
        "default": {
            "_gf_existing_infra": {
                "domain": "infra.example.test",
                "databases": {
                    "{{ instance }}": {"provider": "redis"},
                    "infra-only": {"provider": "postgresql"},
                    "infra.keep_1": {"provider": "redis"},
                },
                "estates": {
                    "foxglove": {"databases": {"infra-estate": {"provider": "mysql"}}}
                },
            },
            "_gf_existing_local_infra": {
                "domain": "localhost.example.test",
                "databases": {
                    "invalid/name": {"provider": "mysql"},
                    "localhost-only": {"provider": "redis"},
                },
                "estates": {
                    "foxglove": {"databases": {"localhost-estate": {"provider": "mysql"}}}
                },
            },
        },
        "estate": {
            "_gf_existing_infra": {
                "databases": {"infra-default": {"provider": "postgresql"}},
                "estates": {
                    "foxglove": {
                        "domain": "foxglove.example.test",
                        "databases": {
                            "{{ instance }}": {"provider": "redis"},
                            "infra-foxglove": {"provider": "mysql"},
                        },
                    },
                    "other": {"databases": {"infra-other": {"provider": "redis"}}},
                },
            },
            "_gf_existing_local_infra": {
                "databases": {"localhost-default": {"provider": "mysql"}},
                "estates": {
                    "foxglove": {
                        "domain": "foxglove.example.test",
                        "databases": {
                            "invalid/name": {"provider": "redis"},
                            "localhost-foxglove": {"provider": "postgresql"},
                        },
                    },
                    "other": {"databases": {"localhost-other": {"provider": "mysql"}}},
                },
            },
        },
    }
    expected_maps = {
        "default": {
            "_gf_existing_infra": {
                "infra-only": {"provider": "postgresql"},
                "infra.keep_1": {"provider": "redis"},
            },
            "_gf_existing_local_infra": {"localhost-only": {"provider": "redis"}},
        },
        "estate": {
            "_gf_existing_infra": {"infra-foxglove": {"provider": "mysql"}},
            "_gf_existing_local_infra": {
                "localhost-foxglove": {"provider": "postgresql"}
            },
        },
    }

    def replace_database_map(root, estate, database_map):
        result = dict(root)
        if estate:
            result["estates"] = dict(root["estates"])
            estate_registry = dict(result["estates"][estate])
            estate_registry["databases"] = database_map
            result["estates"][estate] = estate_registry
        else:
            result["databases"] = database_map
        return result

    for scope, root in roots.items():
        estate = "" if scope == "default" else "foxglove"
        for root_variable in ("_gf_existing_infra", "_gf_existing_local_infra"):
            clean_variable = (
                "_gf_clean_infra_database_registry"
                if root_variable == "_gf_existing_infra"
                else "_gf_clean_local_infra_database_registry"
            )
            cleaned_registry = render(
                memory_task_vars[clean_variable],
                {root_variable: root[root_variable], "_generated_facts_estate": estate},
            )
            assert cleaned_registry == expected_maps[scope][root_variable], cleaned_registry

            expression = memory_task["ansible.builtin.set_fact"][root_variable]
            actual = render(
                expression,
                {
                    root_variable: root[root_variable],
                    clean_variable: cleaned_registry,
                    "_generated_facts_estate": estate,
                },
            )
            expected = replace_database_map(
                root[root_variable], estate, expected_maps[scope][root_variable]
            )
            assert actual == expected, (scope, root_variable, actual)


def database_role_password_sql_uses_psql_stdin():
    tasks = yaml.safe_load(read("ansible/tasks/database/provision.yml"))
    pg_tasks = pg_tasks_file()
    for name in (
        "Database | Create PostgreSQL application role",
        "Database | Rotate PostgreSQL application role password",
    ):
        task = task_named(pg_tasks, name)
        command = task["ansible.builtin.command"]
        assert "--set=database_password={{ _database_password }}" in command["argv"]
        assert "stdin" in command
        assert "--command" not in " ".join(command["argv"])
        assert "PASSWORD :'database_password'" in command["stdin"]


def postgres_superuser_is_an_explicit_database_request():
    defaults = yaml.safe_load(read("ansible/vars/app-defaults/immich.yml"))[
        "immich_defaults"
    ]
    assert defaults["app"]["database"]["postgresql_superuser"] is True

    tasks = yaml.safe_load(read("ansible/tasks/database/provision.yml"))
    pg_tasks = pg_tasks_file()
    request = task_named(tasks, "Database | Assert provisioning request")
    conditions = request["ansible.builtin.assert"]["that"]
    assert any("postgresql_superuser" in condition and "is boolean" in condition for condition in conditions)
    # Only an engine whose provider.yml accepts it takes the superuser request.
    refuse = task_named(tasks, "Database | Refuse a PostgreSQL superuser request for an engine without one")
    assert "database_engine_info.postgresql_superuser" in refuse["ansible.builtin.assert"]["that"]
    assert yaml.safe_load(read("ansible/tasks/providers/database/postgresql/provider.yml"))["postgresql_superuser"] is True
    for engine in ("mysql", "mariadb"):
        assert "postgresql_superuser" not in yaml.safe_load(read(f"ansible/tasks/providers/database/{engine}/provider.yml"))

    status = task_named(pg_tasks, "Database | Read the PostgreSQL role superuser status")
    assert "rolsuper::text" in " ".join(status["ansible.builtin.command"]["argv"])

    create = task_named(pg_tasks, "Database | Create PostgreSQL application role")
    assert "SUPERUSER" in create["ansible.builtin.command"]["stdin"]
    assert "NOSUPERUSER" in create["ansible.builtin.command"]["stdin"]
    assert "_database_role_status.stdout | trim == 'missing'" in create["when"]

    reconcile = task_named(pg_tasks, "Database | Reconcile PostgreSQL application role superuser status"
    )
    alter = " ".join(reconcile["ansible.builtin.command"]["argv"])
    assert "ALTER ROLE" in alter and "SUPERUSER" in alter and "NOSUPERUSER" in alter
    assert any("_database_role_status.stdout | trim != 'missing'" in condition for condition in reconcile["when"])
    assert any("_database_role_status.stdout | trim == 'true'" in condition for condition in reconcile["when"])


def immich_database_extensions_are_prepared_by_the_backend():
    defaults = yaml.safe_load(read("ansible/vars/app-defaults/immich.yml"))[
        "immich_defaults"
    ]
    extensions = defaults["app"]["database"]["extensions"]
    assert extensions == ["vector", "earthdistance"], extensions

    tasks = yaml.safe_load(read("ansible/tasks/database/provision.yml"))
    pg_tasks = pg_tasks_file()
    request = task_named(tasks, "Database | Assert provisioning request")
    allowed = next(
        condition
        for condition in request["ansible.builtin.assert"]["that"]
        if "difference" in condition
    )
    assert "vector" in allowed and "earthdistance" in allowed, allowed

    check = task_named(pg_tasks, "Database | Check whether the PostgreSQL earthdistance extension exists"
    )
    assert "earthdistance" in " ".join(check["ansible.builtin.command"]["argv"])
    enable = task_named(pg_tasks, "Database | Enable the PostgreSQL earthdistance extension")
    command = enable["ansible.builtin.command"]["argv"]
    assert any("CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE" in arg for arg in command)
    assert enable["delegate_to"] == "database_backend_target"
    assert enable["become_user"] == "postgres"


def postgresql_delete_and_redeploy_reconcile_cluster_identity():
    remove_plays = load_playbook(ROOT / "ansible/playbooks/apps/remove.yml")
    unwire_play = next(play for play in remove_plays if play["name"] == "Remove App | Unwire")
    native_play = next(play for play in remove_plays if play["name"].startswith("Remove App | Stop"))
    withdraw = task_named(unwire_play["tasks"], "Withdraw the app's record from its Proxmox guest")
    native_tasks = native_play["tasks"]
    native_block = task_named(native_tasks, "Stop the native service")["block"]
    units_hook = yaml.safe_load(read("ansible/roles/postgresql/tasks/remove-units.yml"))
    data_hook = yaml.safe_load(read("ansible/roles/postgresql/tasks/remove-native-data.yml"))
    inputs_hook = yaml.safe_load(read("ansible/roles/postgresql/tasks/remove-inputs.yml"))
    resolve = task_named(units_hook, "Resolve every PostgreSQL cluster removal unit")
    drop = task_named(data_hook, "Drop PostgreSQL clusters with their configuration when deleting data")
    run_data_hook = task_named(native_block, "Remove the app's own native state")
    assert run_data_hook["ansible.builtin.include_tasks"] == "{{ _rm_hooks }}/remove-native-data.yml"
    assert drop["ansible.builtin.command"]["argv"] == [
        "pg_dropcluster",
        "--stop",
        "{{ _rm_postgresql_cluster[0] }}",
        "{{ _rm_postgresql_cluster[1] }}",
    ]
    assert "_rm_delete_data | bool" in drop["when"]
    assert "^[0-9]+[ ]+" in resolve["loop"] and "^[0-9]+[ ]+" in drop["loop"]
    assert native_block.index(run_data_hook) < native_block.index(
        task_named(native_block, "Delete the data, config and cache paths"))

    # Remove App withdraws guest records before it stops services. PostgreSQL's LXC survives
    # removal, so its identity must be retained through cluster teardown for the next Deploy
    # to reuse instead of reaching the LXC creation seam as an unrecorded existing guest.
    assert remove_plays.index(unwire_play) < remove_plays.index(native_play)
    preserve_identity = unwire_play["vars"]["_rm_preserve_guest_identity"]
    declared = task_named(inputs_hook, "Declare a database backend that keeps its guest record")
    postgresql_removal = {"_rm_kind": "native", "app": "postgresql", "instance": "postgresql-n8n",
                          **declared["ansible.builtin.set_fact"]}
    ordinary_removal = {"_rm_kind": "docker", "app": "n8n", "instance": "n8n"}
    assert render(preserve_identity, postgresql_removal) is True
    assert render(preserve_identity, ordinary_removal) is False
    assert "_rm_preserve_guest_identity | bool" in " ".join(withdraw["when"])
    postgresql_removal["_rm_preserve_guest_identity"] = render(preserve_identity, postgresql_removal)
    ordinary_removal["_rm_preserve_guest_identity"] = render(preserve_identity, ordinary_removal)
    assert condition_result(withdraw["when"][-1], postgresql_removal) is False
    assert condition_result(withdraw["when"][-1], ordinary_removal) is True

    postgres_tasks = yaml.safe_load(read("ansible/roles/postgresql/tasks/native.yml"))
    discover = task_named(postgres_tasks, "PostgreSQL | Discover registered clusters after package installation")
    create = task_named(postgres_tasks, "PostgreSQL | Create main when no cluster is registered")
    stale_guard = task_named(postgres_tasks, "PostgreSQL | Refuse registered clusters with missing data")
    identity_file = task_named(postgres_tasks, "PostgreSQL | Check the existing main cluster identity file")
    assert discover["ansible.builtin.command"]["argv"] == ["pg_lsclusters", "--no-header"]
    assert create["ansible.builtin.command"]["argv"] == [
        "pg_createcluster",
        "{{ app_config.app.version }}",
        "main",
    ]
    assert create["when"] == "_postgresql_main_clusters | length == 0"
    assert identity_file["ansible.builtin.stat"]["path"] == "{{ _postgresql_main_data_directory }}/PG_VERSION"
    assert "_postgresql_main_version_file.stat.isreg" in stale_guard["ansible.builtin.assert"]["that"]
    assert "delete_data=true" in stale_guard["ansible.builtin.assert"]["fail_msg"]
    assert postgres_tasks.index(discover) < postgres_tasks.index(create)
    assert postgres_tasks.index(stale_guard) < postgres_tasks.index(create)


if __name__ == "__main__":
    database_producers_resolve_instance_keys()
    database_vault_upsert_skips_check_mode()
    database_writer_removes_unresolved_keys_and_preserves_other_estates()
    database_role_password_sql_uses_psql_stdin()
    postgres_superuser_is_an_explicit_database_request()
    immich_database_extensions_are_prepared_by_the_backend()
    postgresql_delete_and_redeploy_reconcile_cluster_identity()
    print("ok database fact producers and registry cleanup")
