# Proofs

A proof is a `test-*.py` or `test-*.sh` file that shows one work item does what it claims.
`gate/proofs/active` lists the proofs the test gate runs now, one path per line relative to
the repository root (blank lines and `#` lines are ignored); lint rejects an entry that is
not such a file inside this directory. A proof finds the repository root with
`ROOT` from [`gate/repo_root.py`](../repo_root.py), whatever its depth; the import snippet is in that file.

- A worker writes proofs of its work in `gate/proofs/<work-item>/`; the existing suites
  migrated by #1033 use `gate/proofs/<app>/`.
- It replaces the contents of `active` with its own proofs, clears the list when its work
  has none, and leaves every other proof file in place.
- Anyone may list an earlier proof again to re-run it.
- When a failure an earlier proof covered comes back, that proof moves into `gate/test-*`,
  with a docstring that names the failure.
- When a lab failure recorded in the operator's knowledge file turns out to be a repository
  defect, its fix adds a `gate/test-*` suite whose docstring names that failure.

Per-app folders (each holds that app's migration proofs): `actual-budget/`, `bazarr/`, `bookstack/`, `comfyui/`, `database-backend/`, `deemix/`, `flaresolverr/`, `forgejo/`, `frigate/`, `hi-events/`, `home-assistant/`, `homepage/`, `immich/`, `influxdb/`, `k8s-single-container/`, `jellyseerr/`, `k3s-cluster/`, `karakeep/`, `kometa/`, `lidarr/`, `maintainerr/`, `mailpit/`, `mariadb/`, `mixpost/`, `mysql/`, `n8n/`, `navidrome/`, `nextcloud/`, `ntfy/`, `observability/`, `odoo/`, `ollama/`, `open-webui/`, `pbs/`, `plane/`, `postgresql/`, `prowlarr/`, `qbittorrent/`, `radarr/`, `redis/`, `sabnzbd/`, `searxng/`, `servarr/`, `slskd/`, `tautulli/`, `unpackerr/`, `unpackerr-hosting/`, `uptime-kuma/`, `vaultwarden/`, `wireguard/`.

The `pbs-token-scopes/` proof checks the per-consumer PBS tokens: their ACLs, reuse, the migration from the shared Admin token and the grant kept when a stored copy is missed. The `pbs-encryption/` proof checks backup encryption: the key's creation and reuse, the PVE storage entry, the client script and the refresh of stored client settings. The `bootstrap-config-dir/` proofs check bootstrap's config-directory intake, Bootstrap Platform's baselines, Cutover's seed import and node networking's plan. The `vault-seed-import/` proofs check Import Seed Secrets and bootstrap's seed import on a lab in Vault mode. The `network-prepare/` proof checks the network's seed logins, a device bootstrap from them and a workstation bring-up. The `no-log/` proof checks failed HTTP requests with credentials; the `no-log-reasons/` proofs check that each hidden task gives an allowed reason.

The `database-engine-seam/` proof runs the database engine dispatcher and the
`app.database.engines` check.

The `guest-ownership/` proof exercises deploy VMID collisions and matching guest reuse
through the shared creation guard.

The `k8s-backup-restart/` proof exercises notification and exit status when the dump
container cannot restart its quiesced Deployments.

The `compose-backup/` proof checks that backup resumes only previously running Compose services,
including upload failure and state-query failure.

The `mount-rollback/` proof exercises interrupted mount moves and their retries.

The `pbs-client-image/` proof exercises pinned image builds, archive caching and node imports.

The `ruckus-unleashed/` proof applies a Ruckus Unleashed AP from a workstation (`bring_up`):
a missing seeded passphrase stops it unchanged, a seeded one applies.

The `image-pins/` proof checks image and Action pins, template overrides and Authentik's
empty-tag lookup.

The `local-firewall-rollback/` proof exercises per-member rollback arming and failure cleanup.

The `remove-watchtower/` proof runs the permanent Docker removal guard regression for #1181.

The `caddy-native/` proof checks Caddy's shared native provisioning include and network input.

The `restore-rebase/` proof checks migrated path declarations and the lint guards
against redundant or conflicting restore config hooks.

The `pbs-provisioning/` proof checks that PBS guest provisioning is included from its role.

The `runner-setup/` proof exercises the single-file guest launcher with a local Git
branch, checking the selected head, inherited inputs and cleanup after success and failure.

The `shared-app-wiring/` proof runs the wiring skip matrix and provider validator locally.

The `optional-bootstrap/` proof exercises default deployments, disabled providers, retained
records and recovery skips with local Ansible.

The `pbs-datastore/` proof checks datastore preservation, invalid repository repair and
a second unchanged refresh for Kubernetes and guest files.

The `shared-credentials/` proof renders credential reuse and masking across hosting methods,
Immich's guest-only media field and Mautic's Kubernetes mail validation order.

The `mosquitto/` proof renders the broker configuration and recovery inputs; its
`--docker` option checks anonymous refusal with the shipped image in an isolated container.
Its consumer proof checks named-broker resolution, credential reuse, login add/keep/remove
and Home Assistant config flows; `--docker` verifies real broker authentication and revocation.

The `zigbee2mqtt/` proof runs the shared radio-ownership refusal in both directions
and renders the bridge runtime and persistent recovery inputs. Its recovery proof runs
the frontend canary against a simulated WebSocket, including missing state and offline
coordinator failures.

The `loki/` proof checks log-store retention, network scoping, shared recovery inputs,
and Grafana API convergence across both deployment orders and removal.

The `alloy/` proof renders each guest source profile and exercises collector install,
unchanged reruns, provider absence and maintenance removal with mocked OS actions.

The `paperless-ngx/` proof exercises retained admin credentials, the required document
mount, runtime templates and shared recovery inputs. Its API canary proof rejects
changed PDF bytes, OCR text, tag settings and missing search results after recovery.

The `audiobookshelf/` proof checks read-only media mounts, setup decisions, library reuse
and data-only recovery inputs.

The `miniflux/` proof checks retained admin logins, Compose escaping and database-only recovery inputs.

The `mealie/` proof executes credential decisions against an API fixture and checks
SQLite runtime and quiesced data recovery inputs.

The `radicale/` proof executes user password generation and retention, bcrypt hash reuse,
password changes and login revocation while retaining collection data.

The `nextcloud/` proof exercises admin login retention, durable mount refusal, proxy/cache/SMTP
settings, cron inputs and maintenance-mode cleanup on successful and failed backups.

The `dns-provider-seam/` proof exercises metadata-driven bootstrap and runner prompts,
folder-based validation and unknown-provider refusal without lab services.

The `dns-provider-switch/` proof checks pending-endpoint validation and the operator
job; `gate/test-switch-provider.py` and `gate/test-switch-firewall.py` execute fake-provider migrations.

The `adguard-home/` proof executes first-run setup and existing-login refusal against
a fake API, and renders DNS ports, network access and shared recovery inputs.
Its DNS provider proof exercises authenticated rewrite convergence and Doctor endpoints.

The `reverse-proxy-provider-seam/` proof checks that each reverse-proxy provider folder has every
operation and its bootstrap properties, and that no old wiring file remains.

The `monitoring-provider-seam/` proof checks that the Uptime Kuma provider folder has every monitoring
operation, that no `monitoring` list remains in `providers.yml`, and that shared callers include the provider folder.

The `gotify/` proof executes administrator and `homelab-infra` application reconciliation
against a fake API, including a restored database whose token differs from Vaultwarden,
and renders the Compose file and shared recovery inputs. Its configuration proof runs
the loader through staging, promotion, cancellation and disabled notifications twice.

The `gatus/` proof runs the Gatus monitoring provider's wire, unwire and count operations
against a local directory standing in for the guest: create, repeat unchanged, count, delete.

The `authelia/` proof renders the Authelia role's configuration, Compose file and admin user block with and without platform mail, and checks its catalog entry and app defaults.

The `pdm-cloud-init/` proof checks that PDM deploys as a native cloud-init guest, its pinned install and its remote reconciliation against a fake admin command.

The `database-migrate/` proof executes Authentik’s post-import credential reset against
its password-device API, after the 2026.11 lab run rejected the legacy user setter.
Its Immich proof checks that the saved media root follows the same longest-prefix map
as the assets while preserving unrelated metadata.
It also checks container path destinations against guest mounts while retaining missing-path,
path-boundary and native-path refusals.

The `foundry-vtt/` proof runs the credential check against a missing license key, renders the
Compose file and checks that the migrate hook keeps the target's admin key and license.
