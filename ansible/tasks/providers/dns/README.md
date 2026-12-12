# DNS Provider Operations

Each DNS provider folder (`opnsense/`, `pihole/`) implements three operations:

- `provider.yml` — catalog app identifier (`app: none` for both OPNsense and Pi-hole).
- `wire.yml` — create one DNS record for the app's domain. The account step
  `tasks/providers/dns/opnsense/opnsense-dns-account.yml` is included before `wire.yml`
  when the provider is opnsense.
- `unwire.yml` — delete only the DNS record that `wire.yml` created. The delete is
  scoped to the app's own record (by description `homelab-infra: <instance>`),
  never another instance's or operator's record for the same name.
- `count.yml` — how many DNS records the app has. Reads the provider's own API to
  count records matching the app's FQDN.

Shared code reaches a provider only as
`providers/dns/<dns.provider>/<operation>.yml`, reading the provider from the
registry. It never compares a slot's provider to a literal.
