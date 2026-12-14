# Platform providers

Each migrated slot has a directory and a README defining its operations, inputs and
results: [DNS](dns/README.md), [firewall](firewall/README.md),
[reverse proxy](reverse_proxy/README.md), [notifications](notifications/README.md),
[monitoring](monitoring/README.md), [SSO](sso/README.md) and [mail](mail/README.md).
Other slots still use wiring/unwiring. [Database engines](database/README.md) use the same
folder layout, chosen per app by `app.database` rather than by the infrastructure config.

A provider lives in `<slot>/<provider>/`. Every provider in a slot supplies the same
operation filenames. Shared callers read the service registry and include
`providers/<slot>/<provider>/<operation>.yml`; provider-specific decisions stay here.
The accepted choices are `none` plus the slot's directory names. Adding a provider
means adding its folder, operations and `provider.yml`, never another allowlist.

`provider.yml` declares `app: <catalog id>` or `app: none` for an externally operated
service. Bootstrap deploys a named app through `playbooks/apps/deploy.yml` as the
slot's configured instance. The runner intake asks for a provider as free text and
shows discovered choices. Unknown choices are preserved for early validation without
follow-up prompts. External services ask for host, API key/password and optional API
secret; app-backed services use the catalog app as the initial instance, without a
provider credential prompt. Optional non-secret properties are declared as
`prompts: [{key: property, prompt: Question, default: value}]` and written into the slot.
Provider-specific credentials belong in the app's own Vaultwarden item.

## Switch Provider

`playbooks/maintenance/switch-provider.yml` and the Rundeck **Switch Provider** job
accept `slot=dns`, `slot=reverse_proxy`, `slot=firewall` (see [the firewall slot](#switching-the-firewall-slot)), `slot=notifications` (see [notifications](#switching-the-notifications-slot)), `slot=monitoring` (see [monitoring](#switching-the-monitoring-slot)), `slot=sso` (see [SSO](#switching-the-sso-slot)) and `slot=mail` (see [mail](mail/README.md#switching)). Set `dns.next` to a complete second endpoint first. A missing
`next` refuses before inventory discovery or provider calls. `dns.yml` runs Deploy
and Remove against both endpoints, using `dns-target.yml` to isolate credentials
and resolve managed instance addresses through the owned inventory.

Store the pending endpoint's API fields in `homelab-infra/dns-next`; the current
endpoint continues using `homelab-infra/dns`. OPNsense account issuance writes to
the selected item's name. Neither endpoint inherits the other's credentials.

The switch snapshots deployed instance tags and loads their config through
`wiring/load-caddy-route-configs.yml`. The shared `wiring/resolve-deployed-route.yml`
resolves estates and upstreams, including explicit DNS-only wiring declarations.
It plans every routed record before mutation, wires all next records, and counts
all of them. Any count other than one reports the affected instances and stops
before current records are withdrawn. A repeated run with unchanged config is safe.

The job prints the public endpoint fields to promote in `infrastructure.yml`.
Apply that promotion, retaining any extra next settings and removing `next`, and
move the pending credentials to `homelab-infra/dns`. The job does not edit config
or switch clients' resolver addresses. A provider-call failure may leave next
records in place; repair the cause and rerun with the same configuration.

### Switching the firewall slot

Set `firewall.next` to a complete second endpoint and store its API fields in
`homelab-infra/firewall-next`; the `firewall-admin` item must authenticate on the
endpoint being set up. While `next` is set, `firewall.yml` runs Deploy's `open-access.yml`
and Remove's `withdraw-access.yml` (and the cluster-node alias) on both providers.
`slot=firewall` then runs the next provider's `account.yml`, `base.yml` (where
`firewall.next.base.enabled`, using the next endpoint's own `base`) and `cluster-alias.yml`, opens each deployed instance's declared
access there from its config, and compares `count.yml` on both providers. Any difference,
or an unreadable count, refuses and names the instances before the current provider is
touched; otherwise the current provider's `withdraw-access.yml` runs for every instance.
An instance with no rules left on the current provider is not compared, so a repeat run
after a complete move succeeds. Access a role's deploy hook computes at Deploy time is
not replayed, so such an instance refuses. The current provider's base rules and node
alias stay; retire them with the old firewall, then promote `next` as for DNS.

### Reverse-proxy switch

Set `reverse_proxy.next` to a complete second proxy: an `instance` for an app-backed
provider, or `host` for one whose `provider.yml` has `app: none` (its credentials live in
`homelab-infra/reverse_proxy-next`). Deploying the next Caddy instance records its
registry entry under `reverse_proxy.next` and leaves `reverse_proxy` unchanged.
`reverse_proxy.yml` and `reverse_proxy-target.yml` run Deploy's wiring and Remove's
unwiring on both proxies, isolating each one's endpoint as DNS does.

The switch wires every deployed instance whose `routing.proxy` is not `none` on the next
proxy and counts its routes. A count other than one names the instance and stops, leaving
the current proxy and DNS untouched. Otherwise it runs the DNS provider's `wire.yml` with
the next proxy's address as each record's answer, then the current proxy's `unwire.yml`.
Promote the printed fields and `reverse_proxy-next` credentials as for DNS, then Deploy
the promoted instance again to record its registry entry. A provider whose `count.yml`
reports unknown (Nginx Proxy Manager) refuses as the next proxy.

### Switching the notifications slot

Set `notifications.next` to the second provider with its `instance`, deploy that
instance (its Deploy records host and topic under `notifications.next` and leaves
`notifications` alone), and store its publish credentials in
`homelab-infra/notifications-next` (Gotify's Deploy stores its token there). While `next` is set, `notify.yml` also publishes
through it; only the current provider's result decides whether a notification was
delivered. The job runs in three plays (`switch-notifications.yml`; its per-consumer steps are the
files in `switch-consumers/`):

1. It refuses unless the next provider can render a guest command, adds the next
   provider's channel to Uptime Kuma and its target to PBS beside the current ones, and
   publishes one test through the next provider's `publish.yml`. An undelivered test
   fails the job here; guests, Watchtower and the Jobs have not been touched.
2. On each `lab_managed` guest it rewrites `lab-notify` and, on a Docker host, Watchtower's
   notification URL (schedule kept), both through the shared tasks with the next endpoint.
3. It rewrites the command in each Kubernetes backup Secret that has one, then removes the
   current provider's channel from Uptime Kuma and its target from PBS.

Every step converges, so a repeat after a partial or complete move is safe. Promote
`next` as for DNS; the registry is not edited. For Gotify, Deploy the promoted instance
to record its token in `homelab-infra/notifications` instead of moving credentials
manually. Jobs that were scheduled without a
command (provider `none` at the time) are not given one: Deploy their app again.

### Switching the monitoring slot

Set `monitoring.next` to the second provider with its `instance` and deploy that
instance: its Deploy records its endpoint under `monitoring.next` and leaves `monitoring`
alone; its admin account lives in `homelab-infra/monitoring-next`. While `next` is set,
`monitoring.yml` runs `wire.yml` (Deploy) and `unwire.yml` (Remove) on both providers.
`slot=monitoring` then wires a monitor on the next provider for every deployed instance
with a route, counts each there with `count.yml`, and refuses naming every instance
that does not count exactly one, leaving the current provider untouched. Otherwise it
runs the current provider's `unwire.yml` for every instance and prints the promotion. Deploying an `oidc` app while `sso.next` is set keeps the next client in `homelab-infra/apps/<app>-sso-next`, never replacing its current credentials.

### Switching the SSO slot

Set `sso.next` to the second provider with its `instance` and deploy that instance: its
Deploy records its endpoint under `sso.next` and leaves `sso` alone; its token lives in
`homelab-infra/sso-next`. Users and sessions belong to each provider and do not move: create
the users on the next provider first (the job prints this). While `next` is set,
`sso.yml` runs `wire.yml` (Deploy) and `unwire.yml` (Remove) on both providers, and
every reverse proxy keeps enforcing forward auth through `sso`, never `sso.next`.
`slot=sso` refuses, before any change, while a routed instance has `routing.identity: oidc`:
its deployed client keeps the current issuer and credentials and nothing here migrates it.
Otherwise it wires every routed instance whose identity mode is not `none` on the next
provider and counts there as `check-wiring.yml` expects (one application, plus one provider
for `forward_auth`). It refuses naming each
instance that differs, leaving the current provider and every route unchanged. Otherwise
it rewires every forward-auth route through the next provider, then runs the current
provider's `unwire.yml` for every instance and prints the promotion.
