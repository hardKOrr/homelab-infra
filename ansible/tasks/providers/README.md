# Platform providers

Each migrated slot has a directory and a README defining its operations, inputs and
results: [DNS](dns/README.md), [firewall](firewall/README.md) and
[notifications](notifications/README.md). Other slots still use
wiring/unwiring.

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
accept `slot=dns`, `slot=firewall` (see [the firewall slot](#switching-the-firewall-slot)) and `slot=notifications` (see [notifications](#switching-the-notifications-slot)). Set `dns.next` to a complete second endpoint first. A missing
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

### Switching the notifications slot

Set `notifications.next` to the second provider with its `instance`, deploy that
instance (its Deploy records host and topic under `notifications.next` and leaves
`notifications` alone), and store its publish credentials in
`homelab-infra/notifications-next`. While `next` is set, `notify.yml` also publishes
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
`next` as for DNS; the registry is not edited. Jobs that were scheduled without a
command (provider `none` at the time) are not given one: Deploy their app again.
