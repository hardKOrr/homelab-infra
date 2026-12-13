# Reverse-proxy providers

[Provider layout](../README.md) defines discovery and metadata. Implementations are
`caddy/` (backed by the `caddy` catalog app) and `nginx/` (Nginx Proxy Manager, `app: none`).
Every provider supplies:

| Operation | Inputs | Result |
| --- | --- | --- |
| `wire.yml` | The `wiring_*` contract (`wiring_app_name`, `wiring_domain`, `wiring_upstream_host`, `wiring_upstream_port`, scheme, `wiring_access`, `wiring_identity_mode`) | One route for the app, safe to repeat; exactly one remains |
| `unwire.yml` | `wiring_app_name`, `wiring_domain` | Delete only that route; absence succeeds. Sets `reverse_proxy_unwire_answered` to whether the proxy answered |
| `count.yml` | `wiring_app_name`, `wiring_domain`, existing `_cw_counts` mapping | Update `_cw_counts.route` with the matching routes, or -1 when unreadable |
| `rebuild.yml` | Deployed instances loaded by `wiring/load-caddy-route-configs.yml` | Recreate every deployed app's route on an empty proxy; a no-op where routes persist |
| `guest.yml` | `homelabinfra_config` | Set `reverse_proxy_guest` to the in-lab guest serving the proxy, or empty |

`provider.yml` also declares the bootstrap properties `acme_dns_provider` (the ACME DNS-01
provider whose token bootstrap asks for, and the `dns_challenge` it writes) and
`first_owner_https` (the proxy serves HTTPS for first-owner enrollment). `caddy/`
keeps its route-rebuild helpers (`rebuild-route.yml`, `rebuild-record.yml`) beside `rebuild.yml`.
