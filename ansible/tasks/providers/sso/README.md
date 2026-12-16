# SSO providers

[Provider layout](../README.md) defines discovery and metadata. `authentik/` (app
`authentik`) and `authelia/` (app `authelia`) are the providers; `authentik/wire/` holds the phases its `wire.yml` imports in run order. Authelia has no API: its operations edit `access-rules.yml` and `users_database.yml` on its guest, found through `sso.address`, `sso.config_dir`, `sso.project_dir` and `sso.default_policy`, and wire only `forward_auth` and `catalog` apps (an `oidc` app is refused before any change). Callers include
`providers/sso/<sso.provider>/<operation>.yml` when the provider is not `none`; every
provider has these files:

| File | Inputs | Result |
| --- | --- | --- |
| `wire.yml` | the `wiring_*` contract: `wiring_app_name`, `wiring_identity_mode` (`catalog`, `oidc`, `forward_auth`), `wiring_domain`, and the identity-mode inputs the provider documents | The app's SSO objects for its identity mode, safe to repeat; an `oidc` app also gets its client credentials as facts, unless `wiring_credentials_pending` is true (the next provider of a pending switch): then it keeps them in its own `homelab-infra/apps/<app>-sso-next` item and exports nothing, so the current provider's credentials stay in use until cutover |
| `unwire.yml` | `wiring_app_name`; optional `sso_unwire_optional` | Delete the app's SSO objects whichever shape exists; absence succeeds. An unreachable provider reports instead of failing and sets `sso_unwire_answered`. With `sso_unwire_optional`, skip when the registry has no credential or the app is the SSO provider itself |
| `count.yml` | `wiring_app_name`, existing `_cw_counts` mapping | Update `_cw_counts.sso_application` and `_cw_counts.sso_provider`, or -1 for both when unreadable |
| `drill-owner.yml` | `instance`, `app_config`, `_rat_app` | The recovery drill's lab-only login in the route's access group, stored in `homelab-infra/apps/<app>-drill-owner` |
| `forward-auth.yml` | none | Sets `sso_forward_auth` (below) |

All operations read the registry entry `homelabinfra_infra.sso` (Authentik: `host`,
`token`; Authelia: the fields above, `host` and `portal`). An Authelia `count.yml` counts the app's rule as both objects, and a `catalog` app (`wiring_identity_mode`) as one application with no provider.

## `sso_forward_auth`

The one fact a reverse proxy reads to enforce forward auth. Each reverse-proxy
provider's `wire.yml` includes the provider's `forward-auth.yml` for a `forward_auth`
route and builds its step only from this mapping:

| Key | Meaning |
| --- | --- |
| `upstream` | The provider's base URL with scheme, where the proxy sends verify and pass-through requests |
| `verify_path` | Mapping from reverse-proxy provider name to the path the proxy asks to verify a request |
| `passthrough_paths` | Path prefixes the proxy passes straight to `upstream` (the sign-in endpoints) |
| `signin_path` | Path a proxy that must redirect an unauthenticated request sends the client to |
| `copy_headers` | Mapping from reverse-proxy provider name to the identity headers copied from the verify answer onto the request |
| `delete_headers` | Client headers the proxy deletes from every request, so a client cannot forge identity |
