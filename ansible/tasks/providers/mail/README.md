# Mail providers

[Provider layout](../README.md) defines discovery and metadata. `smtp/` (`app: none`) is
the external SMTP relay and the only provider today. Callers never include a provider's
files directly: `tasks/mail/resolve-mail.yml` and `tasks/firewall/open-app-access.yml`
include [`../mail.yml`](../mail.yml) with `mail_operation` set, which runs the selected
provider's file of that name. Provider `none` is handled by `resolve-mail.yml` itself
(`wiring_mail.enabled` false); a provider without the operation's file fails naming both.

Every provider supplies:

| Operation | Inputs | Result |
| --- | --- | --- |
| `resolve.yml` | the registry entry `homelabinfra_infra.mail` (`host`, `port`, `encryption`, `from_address`, `from_name`, `username`, `password`; the estate overlay is already applied) | `wiring_mail` with `enabled`, `provider`, `host`, `port`, `encryption`, `from_address`, `from_name`, `username`, `password`, the same keys for every provider; fails when a configured provider cannot authenticate |
| `egress.yml` | the resolved `wiring_mail` | `mail_egress` with `address` and `port`: what `firewall.sends_mail` opens |

The password is never authored; it comes from `homelab-infra/mail` (or an estate's item),
or `LAB_MAIL_PASSWORD` before cutover.

## Switching

An app sends through one relay at a time, so while `mail.next` is set every Deploy keeps
resolving from the current provider. Set `mail.next` to a complete endpoint (`provider`
and, for an `app: none` provider, `host` and the other fields) and store its credentials in
`homelab-infra/mail-next`. The **Switch Provider** job with `slot=mail`
([`../switch-mail.yml`](../switch-mail.yml)) redeploys every deployed instance whose app
defaults set `firewall.sends_mail` with `mail_target=next`, which makes `mail.yml` publish
`mail.next` as `mail` for that run. A failed redeploy does not stop the others; the job
then fails naming each instance that did not move, and a repeat converges. Promote
`next` as for [DNS](../README.md#switch-provider).
