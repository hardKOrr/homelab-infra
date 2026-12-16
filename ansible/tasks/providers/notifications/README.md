# Notifications providers

[Provider layout](../README.md) defines discovery and metadata. `ntfy/` and `gotify/` are the
providers today (`app: ntfy`, `app: gotify`). Callers never include a provider's files directly: they
include [`../notifications.yml`](../notifications.yml) with `notifications_operation`
set, which runs the current provider's file of that name. A provider of `none` sends and
sets nothing; a provider without the operation's file fails naming both.

Every provider supplies:

| Operation | Inputs | Result |
| --- | --- | --- |
| `publish.yml` | `notify_title`, `notify_message`, optional `notify_priority` (`min`, `low`, `default`, `high`, `max`; default `default`) | `notify_attempted` (false when the provider has nothing to send to yet), `notify_delivered`, `notify_detail` (HTTP status or `no response`); never fails the play itself |
| `guest-command.yml` | none | `notify_guest_command`, a POSIX `sh` script body, empty when the provider cannot publish yet. Run as `sh -c "$notify_guest_command" lab-notify <title> <message> <priority>`; exit 0 means delivered. It holds the publish credential, so keep it root-only or in a Secret |
| `uptime-kuma.yml` | none | `notify_kuma_settings`: the flat provider part of Kuma's notification payload (`type` and fields) |
| `pbs.yml` | none | `notify_pbs_target`: `name`, `matcher`, `url`, `body_b64` (base64 of the handlebars template PBS fills in), `authorization` (header value or empty), optional `headers` (extra header name to plain value) |
| `gatus.yml` | none | `notify_gatus_alerting`: the `alerting` mapping of a Gatus configuration file, one key (the alert type) |
| `watchtower.yml` | none | `notify_watchtower_url`: a shoutrrr URL |

All operations read the registry entry `homelabinfra_infra.notifications` (ntfy: `host`,
`topic`, `token`, and `user`/`password` for Watchtower; gotify: `host` and the application `token`; its priorities are min 0, low 2, default 5, high 8, max 10). Senders: `tasks/notify.yml` and
`publish` for every play; guests (`lab-notify`, installed by
`tasks/bootstrap/configure-unattended-upgrades.yml`), guest timers and Kubernetes backup
Jobs (`NOTIFY_COMMAND`) run the guest command; Uptime Kuma, PBS and Watchtower take the
consumer files.

Set `notifications_target: next` on the include to run any operation for
`notifications.next` instead (see [Switch Provider](../README.md#switching-the-notifications-slot)).
A provider names its Kuma channel and PBS target so that two endpoints can coexist: the
channel is `homelab-infra <provider>`, and the PBS target `ntfy` or `gotify`, each with the instance
added unless it is the platform's own.
