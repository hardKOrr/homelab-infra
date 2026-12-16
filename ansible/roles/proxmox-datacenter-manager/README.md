# Proxmox Datacenter Manager (PDM)

PDM is an ordinary managed guest: a Debian 13 cloud-init VM that `Deploy` clones from the
template `debian-13-pdm-cloud` (pinned by a snapshot image URL in the app defaults) and
brings under the guest bootstrap contract, like any other native app. The playbook
`playbooks/apps/proxmox-datacenter-manager.yml` is a shim over the shared `deploy.yml`;
the role holds only what is PDM-specific. Placement, sizing, the guest address and DNS
come from the shared guest settings, and the route is internal unless the instance
declares another access mode (Caddy speaks HTTPS to PDM's own certificate on `8443`).

## Install

`tasks/install.yml` adds Proxmox's `pdm-no-subscription` apt repository for `trixie` and
installs the packages and versions pinned in `install.packages`, without recommended
packages (those pull in a Proxmox kernel). The repository keyring is downloaded only when
absent and only if its SHA256 equals `install.repository.key_sha256`; a mismatch stops
Deploy before the repository is added. Once `proxmox-archive-keyring` is installed, apt
owns that file and Deploy leaves it alone. A repeat Deploy on a matching guest changes
nothing.

## Remotes

`remotes` is the complete allow-list. Every remote declares `id`, `type` (`pve` or `pbs`),
`nodes`, `authority` and a Vaultwarden item with hidden `authid` and `token` fields.
Deploy adds each declared remote PDM lacks, removes each undeclared one, and checks every
declared remote with `remote version`. PDM has no per-remote authority setting, so
`authority: read-only` (the default) means the token must be an Auditor token and
`mutating` is an explicit exception. A node whose certificate no public CA signed takes
a `fingerprints: {<node>: <SHA-256>}` entry. This repository never creates tokens, changes
remote systems or clusters, or installs remotes.

## Firewall

With OPNsense configured, `deploy-prepare.yml` adds the PVE nodes' TCP 8006 to the shared
egress rules at `firewall.proxmox_api_sequence` (default `250`), so the exact exception can
precede a broader private-network deny. `deploy-provisioned.yml` runs once the guest has
its address and before the role contacts any remote. It adds a marked inbound TCP 8006
allow from the guest to each locally managed Proxmox node declared by a remote, ahead of
the node's default drop policy; external remotes get no node change. Remove withdraws only
those rules.

## Backup, restore and removal

The standard Backup App, Restore App and Remove jobs apply. The recovery unit is
`app.config_path` (including `remotes.cfg` and the `remotes.shadow` tokens) plus
`app.data_path`; both services stop around the PBS archive. After a restore the role
checks that PDM lists its remotes again. The Remove job leaves `config/apps/<instance>.yml`
and the Vaultwarden items. A lab that still has the old ISO-installed instance removes it
with that release's Remove PDM before the first Deploy of this guest.
