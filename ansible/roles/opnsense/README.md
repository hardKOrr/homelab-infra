# OPNsense appliance

The role renders two things from one template, `templates/config.xml.j2`: the lab's router
and the OPNsense VM app.

## The lab's router

The lab has one router, a physical OPNsense described by `firewall.router` in
`config/infrastructure.yml`. On the workstation,
[`router-config.yml`](../../playbooks/network/router-config.yml) renders its configuration
through `tasks/router-config.yml` into `config/seed/router/conf/config.xml` (mode 0600). The
file holds the router's API accounts and password hashes, so keep it off shared storage
and delete the copy on the disk after the install:

1. Format a USB disk with one FAT32 partition, on an MBR or GPT partition table.
2. Create a `conf` directory on it and copy `config/seed/router/conf/config.xml` into it,
   so the disk holds `/conf/config.xml`.
3. Boot the router from the OPNsense 26.7 installer image with the disk attached. Log in
   as `installer` (password `opnsense`) and choose **Import Config**, then select
   the USB disk. The importer mounts its first partition and restores `/conf/config.xml`.
4. Continue the install. The router boots with its WAN on `firewall.router.wan.interface`
   by DHCP, each served network on `firewall.router.lan.interface` or a VLAN device over
   it, Kea DHCPv4 serving each `dhcp.range`, Unbound as DNS, and the root password and
   `firewall-admin`, `firewall` and `dns` API keys from the seed file.

Reconcile Firewall Base Rules reports any served network the router lacks an interface
for. Deploy OPNsense refuses `firewall.router.instance`.

## The VM app

[`opnsense.yml`](../../playbooks/apps/opnsense.yml) deploys an internal network behind
the lab's router: its WAN takes DHCP from a lab network and its LAN is a bridge of its own.
It imports a checksum-pinned amd64 nano image. The instance declares its VMID, separate
WAN/LAN bridges and bootstrap LAN address in
[`opnsense.example.yml`](../../../config.example/apps/opnsense.example.yml).
The runner must reach that LAN address. The role never adopts the estate's external
firewall, and an occupied VMID must match the instance name and both ownership tags.
Existing disks and wiring are preserved; configuration drift fails before starting.

`tasks/credential.yml` generates missing API pairs in the canonical `firewall-admin`,
`firewall` and `dns` Vaultwarden items, preserving existing values. A partial pair fails.
The root UI password lives in `homelab-infra/apps/<instance>` as `admin_password`.
`templates/config.xml.j2` seeds separate API users with hashed secrets and direct
privileges; the firewall privileges come from the shared account contract.

`tasks/seed.yml` uses checksum-pinned UFS2Tool v4.1 (self-contained Linux amd64) on the
Proxmox node to add `/conf/config.xml` to a private copy of the nano image before import.
It needs `bzip2` and `unzip`. Stock OPNsense's importer is interactive, so this path does
not attach a config disk or use the console. The root-only staging directory is removed
on success and failure. An existing boot disk is never reseeded, including after Restore.

The shared guest-start operation skips guest-agent exec readiness for this appliance;
`tasks/configure.yml` instead waits for the API to accept the saved admin key. The
existing account and enabled base-rule reconciles target this instance's LAN address,
without changing the estate's configured firewall address.

An isolated VM can set `bootstrap.firewall_base` to override the estate's base-rule
inputs for this Deploy only (for example, rules on `lan` instead of estate-only OPT
interfaces). The shared reconciler still applies the enabled contract. Omitted fields
inherit the estate defaults through a recursive merge.

`tasks/drill-canary.yml` saves and checks an API alias with a documentation address.
Its description is `drill-canary-<id>`; its legal alias name uses an underscore prefix
and a hash because OPNsense limits names to 31 alphanumeric or underscore characters.

`tasks/backup.yml` exports the current native `config.xml` through the authenticated
Backup & Restore form and uploads a private controller staging directory through the
shared PBS client on the owned VM's Proxmox node. The runner does not need local
root privileges; private controller and node staging are both cleaned up.
The history-download API does not export current state.
Deploy seeds and reconciles `kern.ipc.tls.enable=0` because the pinned 26.7 image has
[large TLS response corruption](https://github.com/opnsense/core/issues/10556).
HTTPS and native XML identity validation remain enabled.
`tasks/restore.yml` verifies the selected PBS archive, requires a recent independent
pre-restore point, and uploads the XML through the same native form. It observes the
reboot and checks the saved API key before completing. Staging is removed on failure
and success. This restore supports the original instance identity only; the XML's
hostname and LAN address must match. Run its full recovery drill with `--destroy-guest`; its removal isolation
check proves the VM is gone and other owned guests are unchanged.
