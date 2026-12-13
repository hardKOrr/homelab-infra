# Firewall providers

[Provider layout](../README.md) defines discovery and metadata. `opnsense/` is the only
provider today (`app: none`, `router: true`). A provider whose `provider.yml` declares
`router: true` may host `firewall.router`, the lab's physical router; Config Doctor
reports an error naming `firewall.router` and `firewall.provider` otherwise.

Every provider supplies:

| Operation | Inputs | Result |
| --- | --- | --- |
| `open-access.yml` | `wiring_app_name`, `wiring_upstream_host`, `wiring_firewall` (`egress`, `inbound`), optional `wiring_firewall_source`, `wiring_firewall_interface_host` | Exactly the declared rules, each described "homelab-infra: <instance> ...", created or corrected and nothing else touched; safe to repeat; nothing declared opens nothing |
| `withdraw-access.yml` | `wiring_app_name` | Every rule whose description starts "homelab-infra: <instance> " removed, even for a deleted guest; absence succeeds |
| `count.yml` | `wiring_app_name` | `firewall_rule_count`: how many rules the instance owns, or -1 when the provider cannot be read; read-only |
| `base.yml` | the `firewall.base` config | The lab's base rules and aliases, described "homelab-infra: base ..."; run only where `firewall.base.enabled` |
| `cluster-alias.yml` | `firewall_k3s_alias_state` (`present`, `verify`, `absent`), `firewall_k3s_alias_name`, `firewall_k3s_cluster_name`, `firewall_k3s_nodes` | The cluster-node alias the Kubernetes apps use as egress source; only an alias with the homelab-infra description is managed |
| `account.yml` | the selected `homelabinfra_infra.firewall` entry | The provider's own API account exists with exactly the privileges the provider needs; its credential is stored for later runs |

Callers include `providers/firewall/<firewall.provider>/<operation>.yml` only where the
provider is not `none`; `none` opens and withdraws nothing. A router provider may add
`router-interfaces.yml`, which reports router networks lacking an interface. The other
files in a provider folder are its own helpers.

## OPNsense firewall account

Firewall reconciliation includes [`opnsense/account.yml`](opnsense/account.yml)
before app rules, base rules or the k3s node alias. It uses the shared
[`opnsense-account.yml`](../../wiring/opnsense-account.yml) lifecycle to create `homelab-infra-firewall`
with description `Owned by homelab-infra`. Its exact direct privileges come from the
[privilege contract](../../../vars/opnsense-firewall-account.yml); missing privileges are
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

