#!/bin/sh
# The PostgreSQL engine's client (providers/database/README.md): dump, verify, restore or
# inspect one application's named database as its own login, or the whole server.
#
# Runs inside the official client image for the server's major (connection.yml picks it),
# with Docker on the application host or in a Kubernetes recovery Job, or directly on a
# native guest with a version-matched client (client.yml installs it).
#
# usage: database-client.sh dump|verify|restore FILE | inspect
#        database-client.sh server-dump|server-verify|server-load FILE | server-inspect
# env:   DB_ENGINE DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD (verify needs only DB_ENGINE;
#        server actions take no DB_NAME)
#
# dump     one application's named database, as its own login.
# verify   Checks FILE is a loadable dump without connecting, before anything is stopped.
# restore  Replaces the database's contents with FILE.
# inspect  Read only: one line counting the tables and rows a restore would replace.
# server-* the whole server (a Kubernetes backend's own recovery point), as its superuser.
#
# dump     custom format without owners or grants.
# restore  in ONE transaction, drops everything the login owns and loads FILE, skipping
#          extensions (provision.yml creates those as the superuser). A failed load leaves
#          the previous contents.
# server-dump  one pg_dumpall script; server-load drops every database and role but the
#          superuser, loads FILE and keeps this server's own postgres password. DB_USER is
#          the bootstrap superuser, which connects from the pod network only.
set -eu

action=${1:-}
file=${2:-}
case "$action" in
  dump | restore | inspect) required="DB_ENGINE DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD" ;;
  verify) required=DB_ENGINE ;;
  server-dump | server-load | server-inspect) required="DB_ENGINE DB_HOST DB_PORT DB_USER DB_PASSWORD" ;;
  server-verify) required=DB_ENGINE ;;
  *)
    echo "usage: database-client.sh dump|verify|restore FILE | inspect | server-dump|server-verify|server-load FILE | server-inspect" >&2
    exit 64
    ;;
esac
[ -n "$file" ] || [ "$action" = inspect ] || [ "$action" = server-inspect ] || { echo "database-client.sh: FILE is required" >&2; exit 64; }
for name in $required; do
  eval "value=\${$name:-}"
  [ -n "$value" ] || { echo "database-client.sh: $name is required" >&2; exit 64; }
done
case "${DB_NAME:-verify}" in
  *[!A-Za-z0-9_]* | [0-9]*) echo "database-client.sh: unsafe DB_NAME" >&2; exit 64 ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

postgresql() {
  if [ "$action" = verify ]; then
    pg_restore --list "$file" > /dev/null
    return
  fi
  export PGHOST="$DB_HOST" PGPORT="$DB_PORT" PGUSER="$DB_USER" PGDATABASE="$DB_NAME"
  export PGPASSWORD="$DB_PASSWORD"
  if [ "$action" = inspect ]; then
    psql --no-psqlrc --tuples-only --no-align --command="SELECT count(*) || ' tables, '
      || coalesce(sum(n_live_tup), 0) || ' rows (estimated)' FROM pg_stat_user_tables"
    return
  fi
  if [ "$action" = dump ]; then
    pg_dump --format=custom --no-owner --no-acl --file="$work/dump"
    test -s "$work/dump"
    mv "$work/dump" "$file"
    return
  fi
  test -s "$file"
  # DROP OWNED below also drops extensions the application created as its own login (Immich
  # creates unaccent, pg_trgm and uuid-ossp), so the dump's CREATE EXTENSION IF NOT EXISTS
  # entries stay: they skip the extensions provision.yml created and recreate the login's
  # own. Only an extension's owner may comment on it, so those entries go.
  pg_restore --list "$file" \
    | grep -v -E '^[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION ' > "$work/list"
  # Render first, then load: a pipe would let psql commit a truncated script.
  {
    echo 'DROP OWNED BY CURRENT_USER;'
    pg_restore --no-owner --no-acl --use-list="$work/list" --file=- "$file"
  } > "$work/restore.sql"
  psql --no-psqlrc --quiet --set=ON_ERROR_STOP=1 --single-transaction --file="$work/restore.sql"
}

# One PostgreSQL server as a unit: every database, role and grant, as one pg_dumpall script.
# DB_USER is the bootstrap superuser, which connects from the pod network only.
postgresql_server() {
  if [ "$action" = server-verify ]; then
    # pg_dumpall ends a complete script with this line; a cut-off dump lacks it.
    tail -n 5 "$file" | grep -q 'PostgreSQL database cluster dump complete'
    return
  fi
  export PGHOST="$DB_HOST" PGPORT="$DB_PORT" PGUSER="$DB_USER" PGDATABASE=postgres PGPASSWORD="$DB_PASSWORD"
  umask 077
  if [ "$action" = server-inspect ]; then
    # A load drops the connections of the server's readiness probe and its consumers.
    # Reconnect for this read only; never replay a load.
    attempt=0
    until PGCONNECT_TIMEOUT=2 psql --no-psqlrc --tuples-only --no-align \
      --command="SELECT (SELECT count(*) FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres')
        || ' application databases, ' || (SELECT count(*) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'postgres')
        || ' roles'" 2> "$work/inspect.err"; do
      attempt=$((attempt + 1))
      if [ "$attempt" -ge 30 ]; then
        cat "$work/inspect.err" >&2
        return 1
      fi
      sleep 2
    done
    return
  fi
  if [ "$action" = server-dump ]; then
    pg_dumpall --no-sync > "$work/dump"
    tail -n 5 "$work/dump" | grep -q 'PostgreSQL database cluster dump complete'
    mv "$work/dump" "$file"
    return
  fi
  test -s "$file"
  # Start from an empty cluster, so what the point lacks does not survive: every database
  # but the templates is dropped (with its sessions) and `postgres` is created again, then
  # every role but the bootstrap superuser. Names come from the server.
  {
    echo '\set ON_ERROR_STOP on'
    echo '\connect template1'
    psql --no-psqlrc --tuples-only --no-align --command="SELECT format('DROP DATABASE IF EXISTS %I WITH (FORCE);', datname)
      FROM pg_database WHERE NOT datistemplate"
    echo 'CREATE DATABASE postgres;'
    psql --no-psqlrc --tuples-only --no-align --command="SELECT format('DROP ROLE IF EXISTS %I;', rolname)
      FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'postgres'"
    # The point carries the SOURCE server's postgres role and password hash: keep this
    # server's own, which the next connection of this script authenticates with.
    sed -e '/^CREATE ROLE postgres;$/d' -e "/^ALTER ROLE postgres WITH /s/ PASSWORD '[^']*'//" "$file"
  } > "$work/load.sql"
  psql --no-psqlrc --quiet --dbname=template1 --file="$work/load.sql"
}

[ "$DB_ENGINE" = postgresql ] || { echo "database-client.sh: unsupported DB_ENGINE $DB_ENGINE" >&2; exit 64; }
case "$action" in
  server-*) postgresql_server
            [ "$action" = server-inspect ] && exit 0
            echo "database-client.sh: $action $DB_ENGINE server complete ($(wc -c < "$file") bytes)"
            exit 0 ;;
esac
postgresql
[ "$action" = inspect ] && exit 0
echo "database-client.sh: $action $DB_ENGINE database ${DB_NAME:-dump} complete ($(wc -c < "$file") bytes)"
