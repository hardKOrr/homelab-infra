# Playbooks

Entry points that orchestrate roles and [shared task files](../tasks/README.md). Each
playbook's header comment lists its inputs; Rundeck options map to the same inputs.

| Directory | What lives there |
| --- | --- |
| `apps/` | Deploy `<app>.yml` per catalog app, the shared Deploy those become shims of (`deploy.yml`, header lists its hooks and keys), plus Remove (`remove.yml`); [adding an app](apps/README.md) |
| `maintenance/` | Day-2 operations: backup, restore, status, schedules, decommission ([README](maintenance/README.md)) |
| `stacks/` | Cross-app stack operations: media stack wiring, container rollback, Plex troubleshooting |
| `network/` | Check or apply each Proxmox node's bridges (`node-network.yml`), the switches in `network_devices:` (`devices.yml`, also from a workstation with `bring_up`), generate the network's logins into the config directory's seed file (`prepare.yml`), install a device's runner login (`bootstrap-device.yml`), and render the lab's router `config.xml` from `firewall.router` (`router-config.yml`); see the [MikroTik](../roles/network-mikrotik/README.md) [Omada](../roles/network-omada/README.md), [Ruckus Unleashed](../roles/network-ruckus/README.md) and [SLZB coordinator](../roles/network-slzb/README.md) roles |
| `docker/` | Create a Docker stack host |

`bootstrap.yml` prepares the platform once; see [Bootstrap](../../README.md#bootstrap).

`provider.yml` bootstraps a migrated slot through the shared app deployment entry point.
