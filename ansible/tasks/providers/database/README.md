# Database engines

The database backends are catalog apps (`postgresql`, `mysql`, `mariadb`) that an app names
in `app.database` (`provider` is the engine, `instance` the backend). An engine lives in
`<engine>/`: its `provider.yml` and one file per operation. The engines are `postgresql/`,
`mysql/` and `mariadb/`. The shared files in
[`../../database/`](../../database/) never compare an engine to a name: they include
[`../database.yml`](../database.yml) with `database_engine` and `database_operation`, which
runs `<engine>/<operation>.yml` and fails naming both when either is missing. A folder whose
name starts with `_` is shared code, not an engine: `_mysql-compatible/` holds what MariaDB
and MySQL share, and their operation files include it. A new engine, or a new version of
one, is a folder.

Moving an app between engines migrates its data, which no generic step can do, so
`database` takes no `next` and Switch Provider does not accept it. Redis and InfluxDB are
their own kinds: their roles pass their own facts to the shared steps.

## Supported engines per app

An app's defaults list the engines it works with in `app.database.engines`, for example
`engines: [postgresql]`. Deploy, Backup App and Restore App run
[`check-engines.yml`](../../database/check-engines.yml) before any change: an
`app.database` that names a backend of another engine fails, naming the app, the backend
and the supported engines. An app without `engines` accepts any engine.

## provider.yml

| Key | Meaning |
| --- | --- |
| `app` | the catalog app that deploys the backend |
| `label` | the engine's name in messages |
| `client_script` | the engine's client, relative to its folder: `database-client.sh` with actions `dump`, `verify`, `restore`, `inspect` and `server-dump`, `server-verify`, `server-load`, `server-inspect`, reading `DB_ENGINE`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` |
| `dump_file`, `dump_glob` | an application dump's name inside a Kubernetes recovery point, and the pattern a load finds it by |
| `server_file`, `server_user`, `server_contents`, `server_root_hosts` | a whole-server recovery point's file, the superuser that takes it, what it holds, and whether the client takes `DB_ROOT_HOSTS` |
| `postgresql_superuser` | optional; true when the engine accepts that provision request |

## Operations

Every engine supplies these files. All run on the controller and delegate to the backend:
`database_app_target` (a guest backend, added by `resolve-app-database.yml`) or
`database_backend_target` (added by `provision.yml`); a backend on Kubernetes runs its SQL
in the server pod.

| Operation | Inputs | Result |
| --- | --- | --- |
| `connection.yml` | `database_app_config`, `_database_app_backend` (its registry entry), `_database_app_on_kubernetes` | `database_engine_connection`: `server_version` read from the server, `client_image` the official client for that version; fails when the registry entry lacks what the engine needs (MariaDB/MySQL: `client_hosts`) |
| `provision.yml` | `database_provision_config` (`name`, `role`, `instance`, `postgresql_superuser`, `extensions`), `_database_backend`, `_database_password`, `_database_existing_password`, `_database_credential_action` | the database and its login exist with the stored password and their grants; reruns converge |
| `guard.yml` | `database_app_target` | fails before a destructive change the engine refuses (PostgreSQL: a database owned by another role; sets `_database_guard_owner`) |
| `drop.yml` | `database_app_target`, after `guard.yml` | the database and login are gone; a second run changes nothing |
| `client.yml` | `database_app_target`, `database_client_action` (`install`, `dump`, `verify` or `restore`), `database_client_file`, `database_client_password`, optional `database_client_runtime` | the engine's client installed on the current host (`database_client_script`), then run once unless the action is `install`, through [`client-command.yml`](../../database/client-command.yml) |
| `dump.yml` | `database_app_target`, `database_client_file`, `database_client_password` | `database_client_file` holds the named database, taken as the application's login |
| `source-dump.yml` | `migrate_source_database` (`container`, `name`, `user`), `database_source_file` | `database_source_file` holds a database running outside homelab-infra (in `container`, else a native server), in the format `restore.yml` loads; used by Migrate |
| `rows.yml` | `database_app_target`, `migrate_database_tables` (`table`, optional `where`) | `migrate_database_rows` is the number of rows those tables hold in the app's database; a missing table counts 0; used by Migrate's first-deploy check |
| `restore.yml` | the same, after `provision.yml` | the named database holds `database_client_file`'s contents |

The backend roles' recovery drill also uses `canary.yml` (sets `_dbc_scripts` `fresh`,
`create`, `verify`, `drop` and `_dbc_grant_expected`) and `canary-run.yml` (runs
`_dbc_run_script`, sets `_dbc_stdout`); see
[`drill-canary.yml`](../../database/drill-canary.yml).
