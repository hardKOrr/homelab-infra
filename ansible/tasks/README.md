# Shared task files

Reusable flows included by playbooks and roles. Each file's header comment states its
inputs and results. [Shared operations](../README.md#shared-operations) names the file a
role must use for each common operation.

| Directory | What lives there |
| --- | --- |
| `apps/` | Loading an app instance's merged config (`load-config.yml`), the restart handler body (`restart.yml`) and the resolve and guest firewall steps of `playbooks/apps/deploy.yml` (`deploy-resolve.yml`, `deploy-firewall.yml`), guarded durable-mount deletion (`clear-mount.yml`), and exclusive Zigbee radio ownership (`coordinator-ownership.yml`) |
| `app-wiring/` | App-to-app integration: download clients, *arr registrations, media-server setup, indexer proxies, Open WebUI upstreams |
| [`caddy/admin.yml`](caddy/admin.yml) | Request Caddy configuration over SSH or kubectl |
| `backup/` | PBS target resolution and the PBS client (`backup/scripts/pbs-client.sh`) |
| `bitwarden/` | Vaultwarden session checks and item reads and upserts |
| `bootstrap/` | One-time platform setup: PBS, its second copy, unattended upgrades, generated facts |
| `config/` | Config Doctor run and writing user config files |
| `database/` | Database backends, per-app provisioning, dump, restore, drop and the drill canary (`database/scripts/`); each engine's own code is in [`providers/database/`](providers/database/README.md) |
| `drill/` | Recovery drill canary helpers: a command in the app's runtime, the app's URL from the runner, a marker file inside a pod, the SSO drill owner a browser canary signs in as |
| `decommission/` | Whole-lab decommission phases |
| `firewall/` | The shared per-app access step (`open-app-access.yml`) and the router's DHCP reservation; provider operations are in `providers/firewall/` |
| `hosting/` | Hosting-method validation against an app's declared support |
| `kubernetes/` | Cluster workloads and recovery Jobs ([README](kubernetes/README.md)) |
| `kuma/` | Uptime Kuma socket.io session and calls |
| [`mqtt/`](mqtt/README.md) | Named Mosquitto endpoint resolution, consumer logins and password-file reconciliation (`mqtt/scripts/`) |
| `mail/` | The outbound-mail contract |
| `maintenance/` | Schedules, reboots, lab descent and status helpers |
| `migrate/` | The phases of Migrate App (`playbooks/apps/migrate.yml`) and its source path map (`map-path.yml`); `database-*.yml` bring a SQL database across; `source-keep.yml`, `stage.yml` and `place.yml` copy only chosen files |
| `network/` | Address allocation and network resolution; one network device's run (`device.yml`), its runner login (`device-login.yml`, or `device-password-login.yml` for a web interface login) and an access point's SSID passphrases (`ssid-passphrases.yml`); the networks `firewall.router` serves (`router-networks.yml`) |
| `proxmox/` | Guests, placement, devices, tags and ownership ([README](proxmox/README.md)) |
| `recovery/` | Restore method, validation, pre-restore point, target path rebasing and restore swap (`recovery/scripts/`); the phases of Restore App (`restore-app-*.yml`) and Restore Guest (`restore-guest-*.yml`) |
| [`providers/`](providers/README.md) | Slot contracts and provider-owned DNS, firewall and notifications operations |
| `removal/` | The phases of Remove App (`playbooks/apps/remove.yml`), in run order from its header |
| `stack/` | Docker stack host lookup and creation, and an app's Compose deploy (`compose-deploy.yml`) |
| `unwiring/` | Inverse of `wiring/`, used by Remove |
| `vaultwarden/` | The Seed-mode admin token sink |
| `wiring/` | Proxy, DNS, SSO, monitoring and firewall registration ([README](wiring/README.md)) |

Top-level files are cross-cutting helpers: user config loading (`load-user-vars.yml`),
estate resolution, notifications, degradation reporting, guest bootstrap and registering a run-obtained secret for output masking
([`register-secret.yml`](register-secret.yml)). `task-template.yml` is the starting point for a new task file.
