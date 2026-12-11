# `network_devices:` in `config/infrastructure.yml`

Each entry describes one switch, access point or coordinator that the
[network device job](../../playbooks/network/devices.yml) checks or applies. The entry's
`kind` selects the role `roles/network-<kind>/`; the kinds today are listed below.

| Key | Required? | Default / notes |
|---|---|---|
| `network_devices.<name>.kind` | required | `mikrotik` (RouterOS 7 switch), `omada` (TP-Link Omada switch or access point), `ruckus` (Ruckus Unleashed access point) or `slzb` (SMLIGHT Zigbee and Thread coordinator) |
| `network_devices.<name>.address` | required | the device's IPv4 management address; the runner reaches it here |
| `network_devices.<name>.managed` | optional, default `false` | only `true` lets the job read or change the device. Anything else leaves it untouched and withdraws the runner's firewall access to it |
| `network_devices.<name>.ssh_port` | optional, default `22` | the port the runner logs in on; the managed firewall rule opens only this port to `address` |
| `network_devices.<name>.ssh_host_key` | optional | `<type> <base64>` pin. Absent, the first contact records the key in `$LAB_STATE_DIR/network-devices/known_hosts`; a different key afterwards stops the run before it logs in |
| `network_devices.<name>.rollback_seconds` | optional, default `300`, at least `60` (`mikrotik` only) | how long after a change the device waits before loading its pre-change backup by itself |
| `network_devices.<name>.confirm_seconds` | optional, default half of `rollback_seconds` (`omada`: `30`) | how long the runner keeps trying to log in again after a change before it gives up and lets the rollback fire |

Every VLAN a device entry uses is a network key under `networks:` in `config/proxmox.yml`;
the job takes the VLAN ID from that network's `vlan` (after `networks.default` inheritance)
and refuses an entry that writes `pvid`, `vlan-id` or `vlan-ids` itself.

## `kind: mikrotik`

The other keys are RouterOS sections. A section the entry leaves out is never read for
differences and never changed. Property names are RouterOS's own (`vlan-filtering`,
`frame-types`); a property a section leaves out keeps its value on the switch.

| Section | RouterOS menu | Matching |
|---|---|---|
| `identity` | `/system identity` | the name |
| `clock` | `/system clock` | declared properties, e.g. `time-zone-name` |
| `ntp_client` | `/system ntp client`, and `servers:` → `/system ntp client servers` | declared properties; the server list exactly |
| `services` | `/ip service` | `<service>: {properties}`; services cannot be added or removed |
| `bridges` | `/interface bridge` | `<bridge>: {properties}`; other bridges are removed |
| `ports` | `/interface bridge port` | `<interface>: {bridge (default bridge), pvid: <network>, properties}`; other static ports are removed |
| `vlans` | `/interface bridge vlan` | `<network>: {bridge, tagged: [...], untagged: [...]}`; other static entries are removed |
| `management` | `/interface vlan`, `/ip address`, `/ip route` | `{network, interface (default vlan<id>), bridge}`: one VLAN interface on the network's VLAN, `address` with the network's prefix on it, and a default route to the network's gateway; other static entries in those menus are removed |
| `ethernet` | `/interface ethernet` | `<name>: {properties}`; interfaces cannot be added or removed |
| `menus` | any other menu | `"<path>": {set: {properties}}`, or `{key: <property>, items: [...]}` (add `add: false` for items the switch owns), e.g. the CRS3xx switch QoS menus |

`menus` refuses the named sections' menus and the ones that decide who reaches the switch or
hold its rollback (firewall, bridge filter, switch rules, users, SSH, backup, scheduler,
scripts, files). The [role README](../../roles/network-mikrotik/README.md) describes the
check, the management-path guard and the rollback.

The runner's login lives in the Vaultwarden item `homelab-infra/network-devices/<name>`
([secrets](secrets.md)). Before a runner exists, `playbooks/network/prepare.yml` generates it
into the config directory's `seed/secrets.json` under `network-devices.<name>`, which
Cutover imports into that item.

## `kind: omada`

A TP-Link Omada switch or access point. `type` is `switch` (default, configured over its
CLI) or `ap` (an EAP, [below](#kind-omada-type-ap)); any other value is refused. `mode` is
`standalone` (default) or `controller`. In `controller` mode `controller` is required: the
instance name of the [Omada Controller](../../roles/omada-controller/README.md) app that
manages the device. Also optional: `controller_address` (the IPv4 address the switch reaches
that controller on; adoption needs it), `site` (the controller site, default `Default`), and
`controller` on a standalone entry, which names the controller that may still hold the switch
so the job can forget it there. The job moves a switch between the modes only with
`confirm_mode_change=true`. The switch's sections, all optional (a section left out is never
read or changed; under a controller `ntp_client` is refused and `management` is required):

| Key | Matching |
|---|---|
| `identity` | the hostname |
| `ntp_client` | `{timezone: "UTC-06:00", servers: [primary, backup], interval_hours: 11}` |
| `management` | `{network}`: the entry's `address` on that network's VLAN, its prefix, and a default route to its gateway |
| `ports` | `"<type> 1/0/N": {pvid: <network>, tagged: [...], untagged: [...], poe: true\|false}`, named as the switch does (`two-gigabitEthernet`, `ten-gigabitEthernet`). A port that lists `tagged` or `untagged` has exactly those VLANs, so leaving VLAN 1 out removes it; a property a port leaves out is kept; a port not listed is never touched |

VLANs a port or `management` uses are created when missing; other VLANs are never removed.
The [role README](../../roles/network-omada/README.md) has the check, the guard and the save.

### `kind: omada`, `type: ap`

A standalone EAP, driven over its HTTPS web interface (`address`, and `https_port`, default
`443`, the only port the runner's firewall rule opens; `tls_fingerprint`, the SHA-256 of its
self-signed certificate, otherwise pinned on first contact). Its login is `username` and `password` in
the Vaultwarden item, which `prepare.yml` seeds and `bootstrap-device.yml -e kind=omada -e type=ap`
sets on a factory AP. The keys, all optional:

| Key | Matching |
|---|---|
| `identity` | the device name; the AP's web interface cannot rename it, so a different name is listed by check and refused by apply |
| `ssids` | `"<SSID name>": {network, hidden, bands, security}`. `network` is a `networks:` key and the SSID's VLAN is that network's `vlan` (an SSID that writes a VLAN is refused); `hidden` defaults to `false`; `bands` is a list of `2.4`, `5`, `6` and defaults to every band the AP has (a band it lacks is refused); `security` is `wpa2-wpa3` (default) or `wpa2` (WPA3 on firmware without it is refused; the AP has no WPA3-only mode, so `wpa3` is refused too). The name is 1 to 32 bytes. Each SSID the AP has that the entry does not list is removed; without `ssids` the AP's SSIDs and radios are never read or changed. With `ssids`, each radio an SSID's bands use is switched on and every other radio off. Each passphrase is the hidden field `ssid/<SSID name>` of the Vaultwarden item, generated by an apply when absent and kept afterwards, also when the SSID is removed |

The AP's management VLAN and address are never written. A standalone-mode AP a controller
manages is refused; forget it there or reset it.

With `mode: controller` (and `controller`, `controller_address`, `site` as for a switch) the
controller adopts the AP and the job sets `identity` and `ssids` through it, with the same
meaning and defaults; each SSID's VLAN on the controller is its network's `vlan`. `management`
is refused, an adoption that would move the AP to another management VLAN is refused, and
check lists each difference without a write. The job moves an AP between the modes only with
`confirm_mode_change=true`; going back to `standalone` has the controller forget the AP, which
resets it to factory defaults. The job then reserves its `address` on the router and sets its login
from the inventory host `bootstrap_from` names (optional `mac`, `dhcp_reservation: false`). The [role README](../../roles/network-omada/README.md#access-points-type-ap)
has the steps and what to do at an AP that does not answer.

## `kind: ruckus`

A Ruckus access point running Unleashed as its own master (such as the R650), driven over its
HTTPS web interface (`address`, and `https_port`, default `443`, the only port the runner's
firewall rule opens; `tls_fingerprint`, the SHA-256 of its self-signed certificate, otherwise
pinned on first contact). Its login is the AP's own Unleashed admin account, stored as
`username` and `password` in the Vaultwarden item; `prepare.yml` generates none.

| Key | Matching |
|---|---|
| `ssids` | `"<SSID name>": {network, hidden, security}`. `network` is a `networks:` key and the SSID's Access VLAN is that network's `vlan` (an SSID that writes a VLAN is refused); `hidden` defaults to `false`; `security` is `wpa2-wpa3` (default), `wpa2` or `wpa3`. The name is 1 to 32 bytes. Without `ssids` no WLAN is read or changed. Passphrases are as for `omada` access points |

The job changes and removes only WLANs whose description carries `Owned by homelab-infra`, writes
that description on each WLAN it adds, and refuses an entry that declares the name of a WLAN
without it. An apply on Unleashed firmware the role does not list as tested is refused. The
[role README](../../roles/network-ruckus/README.md) has the check, the saved WLAN list and the
guard.

## `kind: slzb`

An SMLIGHT SLZB-MR3U Zigbee and Thread coordinator, driven over its HTTP API (`address`, and
`http_port`, default `80`). It has no SSH login and no rollback: the optional web login is
`username` and `password` in the Vaultwarden item. Its port and VLAN are the switch entry's.

| Key | Required? | Matching |
|---|---|---|
| `network` | required | a `networks:` key (not `default`). The entry's `address` must lie in its cidr, the coordinator must report that address, and its ethernet addressing must be DHCP (the reservation is the DHCP server's); a difference is refused, never changed |
| `firmware` | optional | the pinned SLZB-OS version, such as `v3.4.7`. Default: the stable release in the role's defaults. A different installed version is replaced with the pin |
| `zigbee_mode` | optional, default `coordinator` | radio 0 (EFR32MG24): `coordinator` or `router` |
| `thread` | optional, default `false` | `true` runs the on-device OpenThread Border Router on radio 1 (CC2674P10). `false` leaves that radio as it is |
| `serial_port`, `otbr_port` | optional, `6638` and `8080` | the ports Home Assistant is pointed at ([Home Assistant role](../../roles/home-assistant/README.md)) |

The [role README](../../roles/network-slzb/README.md) has the check and the apply order.
