# Omada Controller

The TP-Link Omada SDN Controller (`docker.io/mbentley/omada-controller`) as a catalog app,
deployed by [`playbooks/apps/deploy.yml`](../../playbooks/apps/README.md) on Docker on the
`network` stack host. Its defaults are in
[`vars/app-defaults/omada-controller.yml`](../../vars/app-defaults/omada-controller.yml);
the Omada devices it manages are the `omada` kind of
[`network_devices`](../../vars/contract/network-devices.md), driven by
[`roles/network-omada`](../network-omada/README.md).

**Hosting.** Docker on a VM is the one supported method. Kubernetes and native guests are
listed with their reasons in `hosting.impossible`; other Docker placements follow through the
Hosting methods issue template.

**Admin login.** Deploy generates the password once, stores it in the Vaultwarden item
`homelab-infra/apps/<instance>` (`admin_user`, `admin_password`) and, while the controller's
first-run setup is open, creates the owner with `files/omada-controller-setup.py`, which
then proves the login on every run. The image documents no environment variable for the
owner, and Omada documents no API for first-run setup: the helper makes the calls the
controller's own setup wizard makes (create the local account, then finish setup with the
controller name, region and time zone), which a controller release may change. The 6.x image
needs a CPU with AVX, so the stack host's `proxmox.floating_vm_cpu_model` must be
`x86-64-v3` or newer, never `x86-64-v2`.
The wizard names the controller's first site after the controller (`app.controller_name`, the
instance name), so a device entry sets `site` to that name; the contract's default `Default`
names no site on a controller Deploy set up.

**Device access.** A device on another network never hears the controller's discovery
broadcast, so `tasks/deploy-prepare.yml` has Deploy open `app.device_ports` (discovery on UDP
29810; adoption and management on TCP 29811-29817; the inform URL on TCP 8088 and 8043) from the network of each Omada device
whose `mode` is `controller`, and from nowhere else. The web UI is reached through the
reverse proxy (HTTPS upstream, self-signed certificate).

**Single sign-on.** The controller documents no OIDC or SAML login for its local accounts, so
`routing.identity` is `catalog`: Authentik publishes the launch tile and the controller keeps
its own login.

**Backup and restore.** `backup.yml` stops the container and archives the data directory (the
database, sites, adopted devices and admin login) as one PBS `data.pxar`; `restore.yml`
swaps it back through the shared restore swap. `drill-canary.yml` writes a site named
`p2-canary-omada-<id>` for the recovery drill.
