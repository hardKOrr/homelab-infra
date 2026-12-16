# Monitoring providers

[Provider layout](../README.md) defines discovery and metadata. `uptime_kuma/` (app
`uptime-kuma`) and `gatus/` (app `gatus`) are the providers today. Without a `monitoring` block, the platform
behaves as `provider: uptime_kuma`, `instance: uptime-kuma`. Callers include
`providers/monitoring/<monitoring.provider>/<operation>.yml` when the provider is not
`none`; every provider supplies:

| Operation | Inputs | Result |
| --- | --- | --- |
| `wire.yml` | `wiring_app_name`, `wiring_monitor_url`, optional `wiring_monitor_type` (`http`, `ping`, `port`), `wiring_monitor_port`, `wiring_interval` | One monitor for the app, safe to repeat; exactly one remains. A provider that cannot be reached records a degradation instead of failing the deploy |
| `unwire.yml` | `wiring_app_name` | Delete only that monitor; absence succeeds. Never fails the removal; sets `kuma_session_ready` and `kuma_call_ok` for Uptime Kuma, which Decommission requires |
| `count.yml` | `wiring_app_name`, existing `_cw_counts` mapping | Update `_cw_counts.monitor` with the matching monitors, or -1 when unreadable |
| `status.yml` | none | `_st_monitors`: the monitor objects Lab Status lists, empty when unreadable |

All operations read the registry entry `homelabinfra_infra.monitoring` (Uptime Kuma:
`host`, `admin_user`, `admin_password`, optional `notification_id`). Only the instance
`monitoring.instance` names records that entry on Deploy.

While `monitoring.next` is set, callers run `wire.yml` and `unwire.yml` through
[`../monitoring.yml`](../README.md#switching-the-monitoring-slot), which publishes each
endpoint as `monitoring` in turn.

Gatus has no write API: its `wire.yml`, `unwire.yml` and `count.yml` edit one
`<app>.yaml` endpoint file per app in the configuration directory over SSH, reading
`address` and `config_dir` from the registry entry (Gatus records `host`, `address` and
`config_dir`, no credentials). The endpoint alerts through the type that the notifications
provider's `gatus.yml` names.
