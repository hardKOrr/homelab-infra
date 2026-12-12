#!/bin/sh
# Recovery hook: sh -s -- create|fresh|verify <drill-id> true|false.
# The lab-only login and retained payload must both survive the recorded recovery point.
set -eu
action=$1
id=$2
final=$3
user="drill-$id"
topic="homelab-infra/drill/$id"
password=$(printf '%s' "$id-mqtt-recovery" | sha256sum | cut -d ' ' -f 1)
passwd=/mosquitto/data/passwd
if [ "$action" = fresh ]; then
    ! grep -q "^$user:" "$passwd"
    mosquitto_passwd -b "$passwd" "$user" "$password"
    trap 'mosquitto_passwd -D "$passwd" "$user"; kill -HUP 1' EXIT
    kill -HUP 1
    sleep 1
    rc=0
    payload=$(mosquitto_sub -h 127.0.0.1 -u "$user" -P "$password" -t "$topic" -C 1 -W 2) || rc=$?
    [ "$rc" = 27 ] && [ -z "$payload" ]
    exit
fi
if [ "$action" = create ]; then
    mosquitto_passwd -b "$passwd" "$user" "$password"
    kill -HUP 1
fi
# Retry a connection after SIGHUP, without hiding a failure to load the password.
if [ "$action" = create ]; then
    attempt=0
    until mosquitto_pub -h 127.0.0.1 -u "$user" -P "$password" -t "$topic" -m "$id" -r -q 1; do
        attempt=$((attempt + 1))
        [ "$attempt" -lt 10 ] || exit 1
        sleep 1
    done
fi
payload=$(mosquitto_sub -h 127.0.0.1 -u "$user" -P "$password" -t "$topic" -C 1 -W 10)
[ "$payload" = "$id" ]
if [ "$final" = true ]; then
    mosquitto_pub -h 127.0.0.1 -u "$user" -P "$password" -t "$topic" -n -r -q 1
    mosquitto_passwd -D "$passwd" "$user"
    kill -HUP 1
fi
