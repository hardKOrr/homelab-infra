# Provider Layout

This directory holds per-slot provider implementations. Each slot has its own
subdirectory (e.g. [`dns/`](dns/README.md)) containing provider folders. A provider folder
(`<provider>/`) contains:

- `provider.yml` — names the catalog app that serves the provider (`app: <catalog id>`),
  or `app: none` for one the operator runs outside homelab-infra.
- `<operation>.yml` — for every operation a provider supplies (e.g. `wire`,
  `unwire`, `count`). Every provider of a slot has the same operation file names.
- `<operation>.yml` files are reached shared code only as
  `providers/<slot>/<provider>/<operation>.yml`, reading the provider from the
  registry. Shared code never compares a slot's provider to a literal.

A slot's accepted providers are `none` plus the names of the folders under
`ansible/tasks/providers/<slot>/`. Adding a provider is adding its folder.

Example DNS slot layout:

```
ansible/tasks/providers/dns/
├── opnsense/
│   ├── provider.yml          # app: none
│   ├── wire.yml              # wire DNS records
│   ├── unwire.yml            # delete DNS records
│   └── count.yml             # count DNS records
└── pihole/
    ├── provider.yml          # app: none
    ├── wire.yml              # wire DNS records
    ├── unwire.yml            # delete DNS records
    └── count.yml             # count DNS records
```
