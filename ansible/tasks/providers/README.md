# Platform providers

Each migrated slot has a directory and a README defining its operations, inputs and
results. [DNS](dns/README.md) is the first slot; other slots still use wiring/unwiring.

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
