# Wiring tasks

[`app.yml`](app.yml) runs reverse proxy, SSO, uptime monitoring and DNS, in that
order, using the recorded providers. Missing providers and `none` skip their step.
Callers pass the usual `wiring_*` inputs and may set `wiring_skip_reverse_proxy`,
`wiring_skip_sso`, `wiring_skip_monitoring` or `wiring_skip_dns` to true. SSO also
respects `wiring_identity_mode: none`.

## Grafana log sources

[`grafana-loki.yml`](grafana-loki.yml) reconciles one Loki source by instance name,
using the `metrics` admin login overlaid from Vaultwarden. Loki and Observability
Deploy call it, and Loki Remove calls its `absent` state before registry pruning.
The API owns this source; Prometheus remains file-provisioned. Keeping Loki out of
Grafana's provisioning files lets its Remove delete it without rewriting a peer's files.
A matching name, URL and proxy access produces no write.

## Authentik

[`authentik.yml`](authentik.yml) checks the SSO wiring contract, then imports its phases
from `authentik/` in run order: `flows.yml`, `proxy-provider.yml`, `oauth2-provider.yml`,
`application.yml`, `access.yml` (access group and user bindings) and `outpost.yml`.

## DNS

The [DNS provider contract](../providers/dns/README.md) owns record operations and
OPNsense account setup. Dispatch uses the service registry's provider folder.

## Reverse proxy source addresses

An app that trusts `X-Forwarded-Proto` only from the platform proxy includes
[`proxy-sources.yml`](proxy-sources.yml) before rendering its web server configuration and
reads `wiring_proxy_sources`, from the `source_addresses` Caddy's Deploy records in the
`reverse_proxy` registry entry.

## OPNsense firewall account

Firewall reconciliation includes [`opnsense-firewall-account.yml`](opnsense-firewall-account.yml)
before app rules, base rules or the k3s node alias. It uses the shared
[`opnsense-account.yml`](opnsense-account.yml) lifecycle to create `homelab-infra-firewall`
with description `Owned by homelab-infra`. Its exact direct privileges come from the
[privilege contract](../../vars/opnsense-firewall-account.yml); missing privileges are
added and extras removed, with no groups, shell or SSH keys.
Per-app rule wiring skips account management when neither egress nor inbound access is declared.

Only account management authenticates with `homelab-infra/firewall-admin`. The generated
pair is stored as hidden `api_key` and `api_secret` fields in `homelab-infra/firewall`,
then recursively overlaid in memory for the current Deploy. The firewall key must read
filter rules and must be denied Unbound access. Other accounts and existing rules remain
untouched. A foreign description refuses adoption. Repeat runs preserve the pair;
a mismatch fails until an operator requests `-e opnsense_firewall_rotate_key=true`.
Rotation recreates only this owned user and revokes its old keys before storing a new pair.
A failed vault write requires that explicit recovery input because OPNsense returns the
secret only once. The prior hand-made firewall account can be removed after app and alias
reconciliation has been validated with the new credential.

`resolve-deployed-route.yml` shares estate and upstream resolution between Caddy route
replay and DNS switching; `load-caddy-route-configs.yml` snapshots deployed app configs.
