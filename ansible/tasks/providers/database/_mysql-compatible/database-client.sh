#!/bin/sh
# The MariaDB and MySQL engines' client (providers/database/README.md): dump, verify,
# restore or inspect one application's named database as its own login, or the whole server.
# DB_ENGINE (mariadb or mysql) picks the client binaries.
#
# Runs inside the official client image for the server's major.minor (connection.yml picks
# it), with Docker on the application host or in a Kubernetes recovery Job, or directly on a
# native guest with the distribution's MariaDB client (client.yml installs it).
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
# dump     one consistent SQL transaction, no CREATE DATABASE.
# restore  recreates the database with its previous character set and collation, then
#          loads FILE without any `USE` or `CREATE DATABASE` it carries.
# server-dump  every schema and the grant tables at one point (global read lock).
# server-load  drops every application schema, loads FILE, then sets the root password
#          back to DB_PASSWORD: the point carries the SOURCE server's root hash, and the
#          target's own credential must keep working. DB_ROOT_HOSTS lists the root account
#          hosts (default: localhost). DB_USER is root, which connects from inside the
#          cluster only.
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

mysql_compatible() {
  if [ "$action" = verify ]; then
    grep -q '^CREATE TABLE ' "$file"
    return
  fi
  if [ "$DB_ENGINE" = mariadb ]; then
    client=mariadb dump=mariadb-dump extra="--routines --events"
  else
    client=mysql dump=mysqldump extra=
    # Oracle's mysqldump takes this; the MariaDB-provided one a native guest installs
    # (Debian ships no Oracle client) does not.
    if "$dump" --help 2>/dev/null | grep -q -- --set-gtid-purged; then extra=--set-gtid-purged=OFF; fi
  fi
  umask 077
  printf '[client]\nuser="%s"\npassword="%s"\nhost="%s"\nport=%s\n' \
    "$DB_USER" "$DB_PASSWORD" "$DB_HOST" "$DB_PORT" > "$work/client.cnf"
  if [ "$action" = inspect ]; then
    "$client" --defaults-extra-file="$work/client.cnf" --batch --skip-column-names \
      --execute="SELECT CONCAT(COUNT(*), ' tables, ', COALESCE(SUM(TABLE_ROWS), 0),
        ' rows (estimated)') FROM information_schema.TABLES WHERE TABLE_SCHEMA = '$DB_NAME'"
    return
  fi
  if [ "$action" = dump ]; then
    # shellcheck disable=SC2086 # $extra holds engine-specific flags
    "$dump" --defaults-extra-file="$work/client.cnf" --single-transaction --quick \
      --hex-blob --triggers --no-tablespaces $extra "$DB_NAME" > "$work/dump"
    grep -q '^CREATE TABLE ' "$work/dump"
    mv "$work/dump" "$file"
    return
  fi
  test -s "$file"
  charset=$("$client" --defaults-extra-file="$work/client.cnf" --batch --skip-column-names \
    --execute="SELECT CONCAT(DEFAULT_CHARACTER_SET_NAME, ' COLLATE ', DEFAULT_COLLATION_NAME)
      FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = '$DB_NAME'")
  [ -n "$charset" ] || { echo "database $DB_NAME does not exist; provision it first" >&2; exit 65; }
  "$client" --defaults-extra-file="$work/client.cnf" --execute="
    DROP DATABASE \`$DB_NAME\`;
    CREATE DATABASE \`$DB_NAME\` CHARACTER SET $charset;"
  # A dump taken with --databases names its source; drop those lines so a restore into a
  # new destination can never switch to, or create, the source database.
  sed -e '/^USE `[^`]*`;$/d' -e '/^CREATE DATABASE /d' "$file" > "$work/load.sql"
  "$client" --defaults-extra-file="$work/client.cnf" --database="$DB_NAME" < "$work/load.sql"
}

# One MariaDB or MySQL server as a unit: all schemas, routines, events, triggers and grants.
sql_server() {
  if [ "$action" = server-verify ]; then
    grep -q '^CREATE TABLE ' "$file"
    return
  fi
  if [ "$DB_ENGINE" = mariadb ]; then
    client=mariadb dump=mariadb-dump extra=
  else
    client=mysql dump=mysqldump extra=--set-gtid-purged=OFF
  fi
  umask 077
  printf '[client]\nuser="%s"\npassword="%s"\nhost="%s"\nport=%s\n' \
    "$DB_USER" "$DB_PASSWORD" "$DB_HOST" "$DB_PORT" > "$work/client.cnf"
  system="'information_schema', 'performance_schema', 'mysql', 'sys'"
  if [ "$action" = server-inspect ]; then
    # Reloading grant tables can briefly withdraw the server's Service endpoints while
    # its readiness probe catches up. Reconnect for this read only; never replay a load.
    attempt=0
    until "$client" --defaults-extra-file="$work/client.cnf" --connect-timeout=2 --batch --skip-column-names \
      --execute="SELECT CONCAT(COUNT(DISTINCT TABLE_SCHEMA), ' schemas, ', COUNT(*),
        ' tables') FROM information_schema.TABLES WHERE TABLE_SCHEMA NOT IN ($system)" \
      2> "$work/inspect.err"; do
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
    # shellcheck disable=SC2086 # $extra holds engine-specific flags
    "$dump" --defaults-extra-file="$work/client.cnf" --all-databases --lock-all-tables \
      --routines --events --triggers --hex-blob --flush-privileges --skip-dump-date $extra \
      > "$work/dump"
    grep -q '^CREATE TABLE ' "$work/dump"
    mv "$work/dump" "$file"
    return
  fi
  test -s "$file"
  # Drop first, so tables the point lacks do not survive. Names come from the server.
  "$client" --defaults-extra-file="$work/client.cnf" --batch --skip-column-names \
    --execute="SELECT CONCAT('DROP DATABASE IF EXISTS \`', REPLACE(SCHEMA_NAME, '\`', '\`\`'), '\`;')
      FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN ($system)" > "$work/drop.sql"
  "$client" --defaults-extra-file="$work/client.cnf" < "$work/drop.sql"
  # The same session loads the point and then re-keys root, so the credential this run
  # used keeps working after the point's own grant tables take effect.
  case "$DB_PASSWORD" in
    *[!A-Za-z0-9_.-]*) echo "database-client.sh: the root password must use letters, digits, '.', '_' and '-'" >&2; exit 64 ;;
  esac
  {
    cat "$file"
    echo 'FLUSH PRIVILEGES;'
    for host in localhost ${DB_ROOT_HOSTS:-}; do
      echo "ALTER USER IF EXISTS 'root'@'$host' IDENTIFIED BY '$DB_PASSWORD';"
    done
    echo 'FLUSH PRIVILEGES;'
  } > "$work/load.sql"
  "$client" --defaults-extra-file="$work/client.cnf" < "$work/load.sql"
}

case "$DB_ENGINE" in
  mariadb | mysql) ;;
  *) echo "database-client.sh: unsupported DB_ENGINE $DB_ENGINE" >&2; exit 64 ;;
esac
case "$action" in
  server-*) sql_server
            [ "$action" = server-inspect ] && exit 0
            echo "database-client.sh: $action $DB_ENGINE server complete ($(wc -c < "$file") bytes)"
            exit 0 ;;
esac
mysql_compatible
[ "$action" = inspect ] && exit 0
echo "database-client.sh: $action $DB_ENGINE database ${DB_NAME:-dump} complete ($(wc -c < "$file") bytes)"
