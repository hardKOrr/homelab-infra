#!/bin/sh
# Whole-server recovery client for the Redis and InfluxDB backends, which are their own
# kinds rather than database engines (the engines' clients live in
# tasks/providers/database/). kubernetes-recovery-step.yml runs it in a recovery Job.
#
# usage: database-client.sh server-dump|server-verify|server-load FILE | server-inspect
# env:   DB_ENGINE (redis|influxdb) DB_HOST DB_PORT DB_USER DB_PASSWORD
#
# Whole Redis server (DB_ENGINE=redis, DB_USER the ACL login, FILE named *.rdb): the point is
# the RDB beside its ACL users, `<name>.acl`, taken and loaded over the network.
#   server-dump    redis-cli --rdb (a consistent snapshot through replication) and ACL LIST.
#   server-load    makes the running server a replica of a throwaway Redis that holds FILE,
#                  waits for the full sync, promotes it again and saves. The point's `default`
#                  user is skipped: this server keeps its own login. DB_HOST is the server.
#
# Whole InfluxDB OSS v2 server (DB_ENGINE=influxdb, DB_PASSWORD its operator token, FILE a
# tar of an `influx backup` directory; DB_USER and DB_NAME are not used):
#   server-dump    `influx backup` over HTTP: metadata (users, tokens, orgs), every bucket.
#   server-load    `influx restore --full` into the running server. The point's operator
#                  token replaces the target's, so server-inspect then uses
#                  DB_RESTORED_PASSWORD when it is set.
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

# One Redis server as a unit: the data set as an RDB, its ACL users beside it.
redis_server() {
  acl="${file%.rdb}.acl"
  if [ "$action" = server-verify ]; then
    redis-check-rdb "$file" > /dev/null
    [ -s "$acl" ]
    return
  fi
  export REDISCLI_AUTH="$DB_PASSWORD"
  # -e: exit non-zero on an error reply, which redis-cli otherwise prints and ignores.
  cli() { redis-cli -e --no-auth-warning --user "$DB_USER" -h "$DB_HOST" -p "$DB_PORT" "$@"; }
  umask 077
  if [ "$action" = server-inspect ]; then
    attempt=0
    until out=$(cli DBSIZE 2> "$work/inspect.err") && cli ACL USERS > "$work/users" 2>> "$work/inspect.err"; do
      attempt=$((attempt + 1))
      if [ "$attempt" -ge 30 ]; then
        cat "$work/inspect.err" >&2
        return 1
      fi
      sleep 2
    done
    case "$out" in '' | *[!0-9]*) echo "database-client.sh: unexpected DBSIZE reply: $out" >&2; return 1 ;; esac
    echo "$out keys, $(wc -l < "$work/users") ACL users"
    return
  fi
  if [ "$action" = server-dump ]; then
    cli --rdb "$work/dump.rdb" > /dev/null
    redis-check-rdb "$work/dump.rdb" > /dev/null
    cli ACL LIST > "$work/dump.acl"
    test -s "$work/dump.acl"
    mv "$work/dump.acl" "$acl"
    mv "$work/dump.rdb" "$file"
    return
  fi
  test -s "$file"
  # A throwaway master holds the point; the target replicates it, which replaces its whole
  # data set. The Job pod's address is reachable from the target over the pod network.
  cp "$file" "$work/point.rdb"
  redis-server --port 6390 --bind 0.0.0.0 --protected-mode no --dir "$work" \
    --dbfilename point.rdb --save "" --appendonly no > "$work/master.log" 2>&1 &
  master=$!
  # Whatever ends the load, a target still replicating from the throwaway master is
  # promoted again first: it would otherwise stay read-only, chasing a dead master.
  replicating=0
  redis_cleanup() {
    if [ "$replicating" = 1 ]; then cli REPLICAOF NO ONE > /dev/null 2>&1 || true; fi
    kill "$master" 2> /dev/null || true
    rm -rf "$work"
  }
  trap redis_cleanup EXIT
  trap 'exit 143' INT TERM
  attempt=0
  until [ "$(redis-cli -p 6390 ping 2> /dev/null)" = PONG ]; do
    attempt=$((attempt + 1))
    [ "$attempt" -lt 60 ] || { cat "$work/master.log" >&2; echo "database-client.sh: the throwaway Redis did not start" >&2; exit 1; }
    sleep 1
  done
  replicating=1
  cli REPLICAOF "$(hostname -i | cut -d' ' -f1)" 6390 > /dev/null
  attempt=0
  until cli INFO replication > "$work/info" && grep -q '^master_link_status:up' "$work/info"; do
    attempt=$((attempt + 1))
    [ "$attempt" -lt "${SYNC_WAIT:-120}" ] || { echo "database-client.sh: the full sync did not finish" >&2; exit 1; }
    sleep 1
  done
  cli REPLICAOF NO ONE > /dev/null
  replicating=0
  # Users: the point's, but never its `default` (this server's login stays as deployed).
  # Each list lands in a file first, so a failed command stops the script (a pipe would not).
  cli ACL LIST > "$work/current.acl"
  grep '^user ' "$work/current.acl" | grep -v '^user default ' > "$work/current.users" || true
  while read -r _ name _; do
    cli ACL DELUSER "$name" > /dev/null
  done < "$work/current.users"
  grep '^user ' "$acl" | grep -v '^user default ' > "$work/point.users" || true
  set -f
  while read -r _ name rules; do
    # shellcheck disable=SC2086 # the rules are separate ACL SETUSER arguments
    cli ACL SETUSER "$name" $rules > /dev/null
  done < "$work/point.users"
  set +f
  cli ACL SAVE > /dev/null
  cli SAVE > /dev/null
}

# One InfluxDB server as a unit: its metadata and every bucket, as one tar.
influxdb_server() {
  if [ "$action" = server-verify ]; then
    tar -tf "$file" | grep -q '\.manifest$'
    return
  fi
  url="http://$DB_HOST:$DB_PORT"
  if [ "$action" = server-inspect ]; then
    token="${DB_RESTORED_PASSWORD:-$DB_PASSWORD}"
    attempt=0
    until curl -fsS -H "Authorization: Token $token" "$url/api/v2/buckets?limit=100" > "$work/buckets" 2> "$work/inspect.err"; do
      attempt=$((attempt + 1))
      if [ "$attempt" -ge 30 ]; then
        cat "$work/inspect.err" >&2
        return 1
      fi
      sleep 2
    done
    echo "$(grep -o '"orgID"' "$work/buckets" | wc -l) buckets"
    return
  fi
  umask 077
  if [ "$action" = server-dump ]; then
    mkdir "$work/backup"
    influx backup "$work/backup" --host "$url" --token "$DB_PASSWORD" > /dev/null
    tar -cf "$work/dump.tar" -C "$work/backup" .
    test -s "$work/dump.tar"
    mv "$work/dump.tar" "$file"
    return
  fi
  test -s "$file"
  mkdir "$work/point"
  tar -xf "$file" -C "$work/point"
  influx restore "$work/point" --full --host "$url" --token "$DB_PASSWORD" > /dev/null
}

case "$DB_ENGINE" in
  redis | influxdb) ;;
  *) echo "database-client.sh: unsupported DB_ENGINE $DB_ENGINE" >&2; exit 64 ;;
esac
case "$action" in
  server-*) case "$DB_ENGINE" in redis) redis_server ;; *) influxdb_server ;; esac
            [ "$action" = server-inspect ] && exit 0
            echo "database-client.sh: $action $DB_ENGINE server complete ($(wc -c < "$file") bytes)"
            exit 0 ;;
esac
echo "database-client.sh: $action needs a server action for $DB_ENGINE" >&2
exit 64
