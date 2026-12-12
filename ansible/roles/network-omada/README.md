# TP-Link Omada switches

The `omada` kind of [`network_devices`](../../vars/contract/network-devices.md), for a
switch such as the SG2210XMP-M2 that runs standalone. The shared
[network device job](../../playbooks/network/devices.yml) reaches this kind through
`tasks/access.yml` (the SSH port), `tasks/reconcile.yml` (check or apply) and
`tasks/bootstrap.yml` (initializes the administrator over HTTPS). `files/omada.py` drives the switch's CLI and
`files/omada_model.py` turns the entry into commands, differences and the guard below.

The switch holds one SSH key file and its CLI runs no command given on the `ssh` command
line, so the runner logs in with the key already on the switch (store it, with `username`,
in the device's Vaultwarden item) and drives one interactive `ssh -tt` session by prompt.
Each session ends with `end`, then `exit` from privileged EXEC and `exit` from user EXEC;
the switch closes SSH without an exit status (OpenSSH reports 255). Closing stdin alone
can leave its few session slots occupied. A hung banner exchange needs operator recovery,
not repeated login attempts. Host key pinning and the management-path refusal work as for MikroTik. Under a
controller (`mode: controller`) the standalone tasks read and change nothing; see
[Under a controller](#under-a-controller).

**Check** reads `show running-config` and `show startup-config` and lists each difference
for the declared sections: identity, NTP client, management interface and gateway, and per
port VLAN membership, PVID and PoE. It changes nothing. When the running configuration
matches but the startup configuration does not, it reports the unsaved changes.

**Management-path guard.** The runner's own port is unknown, so a change that moves the
management address, VLAN or gateway, or removes, retags or makes untagged the management
VLAN on any port that carries it, refuses the whole apply.

**Apply** changes the running configuration, logs in again from the runner (retrying until
`confirm_seconds`), reads the running configuration again and only then runs
`copy running-config startup-config`. If the runner cannot log in again or the switch still
differs, the job fails and the startup configuration stays as it was. **A power cycle
restores the last saved configuration**, so an unconfirmed change is undone by power cycling
the switch. `withhold_confirmation=true` stops after the change, for that drill.

## Confirmed on the switch

Run against the lab's SG2210XMP-M2 (firmware 1.0.16): `interface <type> 1/0/N` for one port,
`switchport general allowed vlan <id> tagged|untagged`, `switchport pvid`, `power inline
supply`, `no switchport general allowed vlan <id>` (the running configuration then shows the
port without VLAN 1), `copy running-config startup-config`, `show startup-config` and
`terminal length 0`. The legacy `ssh-rsa` and group14 options in `files/omada.py` are
needed. The CLI ends a command on a carriage return only. The running configuration reads
`hostname "<name>"`, `system-time ntp <UTC±HH:MM> <server> <server> <hours>` (more servers
may follow the hours), `interface vlan <id>` with `ip address <a> <m>`, and
`ip route 0.0.0.0 0.0.0.0 <gateway>`. Their set forms (`hostname <name>`, `vlan <id>` with
`name <name>`, `ip address` under `interface vlan <id>`, `ip route`) were run while bringing a
reset switch back by hand.

**At factory defaults** the switch answers only untagged VLAN 1, by DHCP or else at
`192.168.0.1`. Initialize its administrator before using SSH; firmware 1.0.27 required
administrator creation through HTTPS first, and reset SSH connections before it was done.
Older firmware prompts the first `admin`/`admin` CLI login for a new password. Use the hidden `password` and `username` in the device item (switch default: `admin`).
Prepare and the device job generate missing credentials once; bootstrap uses that stored
login over the AP's shared pinned HTTPS transport. Never retain a separate hand-chosen password.
The CLI takes a public key only from a TFTP server:
`ip ssh download v2 <file> ip-address <server>` in `configure` mode, for the `admin` user.
For standalone setup, set the management VLAN interface, gateway and uplink trunk, check
that the address answers, then `copy running-config startup-config`. For adoption, use
the minimal factory preparation below instead; do not apply standalone setup first.

## Under a controller

`tasks/reconcile-switch.yml` sends a switch whose mode is `controller`, or whose entry still
names a `controller`, through `tasks/reconcile-switch-controller.yml` and `files/omada_ctl.py`
first. The script logs in to the [Omada Controller](../omada-controller/README.md) app named
by `controller` with the admin login in Vaultwarden (`homelab-infra/apps/<instance>`), finds the
switch there by its `address`, and compares or changes the controller's configuration for it.
Only when the switch is not under a controller does `omada.py` then run as above.

**Controller address: inform URL, not DHCP option 138.** The switch is given the controller's
address as its inform URL through its own CLI before adoption: `controller_address` as a bare IP
address or hostname, the form the switch's Inform URL/IP Address field takes. Option 138
needs the DHCP server of the switch's network to carry it, and homelab-infra does not own that
server; the CLI is already how the runner reaches the switch, so the address is set where the
job can see it and check it. The controller's device ports are opened from the switch's network
by the controller's Deploy.

**Switch-side inform setting (SG2210XMP-M2, firmware 1.0.16 Build 20251031).**
Confirmed through the lab switch's CLI: in `configure` mode,
`controller inform-url <omada-ip>` replaces the held value and `controller discover`
enables discovery; the job sends both. `end` and
`show controller` read it back. The firmware appends
`?dPort=29810&mPort=0&omadacId=<controller-id>` itself. Passing a query string duplicates
it, and `?` invokes CLI help. The job therefore strips scheme, port, path and query and
passes only the host. Cloud-based controller management was disabled during this check;
it is separate from the local controller's inform setting. The
[vendor CLI reference](https://static.tp-link.com/upload/manual/2026/202604/20260423/1900002754_Managed%20Switch_Multi-model_CLI.pdf)
documents `no controller inform-url` to clear it, and says `controller discover` controls
broadcast discovery, independently of a specified controller's unicast discovery.
**The uplink carries management untagged.** On both ends of the switch's uplink the
management network is the native, untagged VLAN: the core port has `pvid: management`,
`frame-types: admit-all` and management untagged; the Omada uplink has
`untagged: [management]`, `pvid: management` and the other networks tagged. A factory
switch, which speaks only untagged VLAN 1, then lands in the management network, and the
cable stays untagged before and after adoption. Other core trunks stay tagged-only.

**The site's Default network carries management.** A switch's management interface and each
port's native VLAN refer to the controller's built-in Default network, so changing Default's
VLAN moves them together in one push and the untagged uplink keeps working. The role never
creates a separate network for the management VLAN, and refuses an adoption while another
controller network holds it. Moving the management interface alone does not work on 6.3: a
static address in the subnet another interface holds is refused (`-33555`), and changing the
uplink's native VLAN first cuts the switch off.

**Factory preparation** (SG2210XMP-M2, firmware 1.0.27 Build 20260804), from a host on the
management network with a temporary address in `192.168.0.0/24`:

- Initialize the administrator over HTTPS with the item's stored login
  (`playbooks/network/bootstrap-device.yml`, `kind=omada`).
- Over SSH with that login: `ip route 0.0.0.0 0.0.0.0 <gateway>`, the host-only
  `controller inform-url` and `controller discover` as above, then on `interface vlan 1`,
  last because it ends the session, `ip address <address> <mask>`.

The address stays on VLAN 1: the switch sent no informs with its address on the management
VLAN's own interface, though it reached the controller from there. Within a minute the
controller lists the switch as pending; `show controller` can still say `Connection Status:
Disabled`. If a switch does not appear within `rejoin_seconds`, the job fails with its current
`show controller` output, or the SSH failure if that output cannot be read.

**Apply**, for a switch the controller has not adopted, sets the other networks the entry
uses, gives the switch the inform URL (skipped when it is already pending), and then:

1. puts Default on VLAN 1, so the controller keeps the switch's static VLAN 1 address at
   adoption (with Default on another VLAN it gives the switch DHCP with fallback
   `192.168.0.1`);
2. adopts it with `mac`, `username` and the item's hidden `password` (without the login the
   controller answers `-39003`);
3. moves Default to the management VLAN and waits for the switch to answer the controller;
4. sets the management interface to the entry's static address if the controller holds
   anything else;
5. sets the ports, each read back.

Adoption refuses before writes if any other adopted device is on the site, including
disconnected devices: summary records cannot prove their management or port profiles
are independent of Default.

Every device on the site that uses Default moves with steps 1 and 3, each move one push over
its untagged uplink. **Check** reports each difference between the controller's configuration
(networks, name, port VLANs and PoE) and the entry, and sends no write. A switch already
adopted gets only the differing settings. `ntp_client` is a controller site setting and is
refused in this mode, and `management` is required.

**The management VLAN in the switch record.** `/sites/<site-id>/switches/<switch-mac>` carries
flat `mvlanNetworkId`, the id of the network its management interface is on; on the real
switch there was no `mvlanEnable` or `mvlanSetting`. With no management VLAN of its own a
switch uses Default, so a record whose nested `mvlanSetting.mode` is `0` or whose flat
`mvlanEnable` is `false` reads as Default's VLAN; those two forms come from the controller's
classes and are covered by fakes. `/sites/<site-id>/switches/<switch-mac>/networks` lists the
switch's VLAN interfaces, the management one with `mvlan: true` and its addressing under `ip`
(`mode` `0` static with `ip`, `netmask` and `gateway`; `1` DHCP with `fallbackIp`). The
record's `ipSetting` shows `configIp` and `configMask`.

**Ports.** Controller 6.3's port PATCH applies non-VLAN settings but takes VLANs from the
port's profile. The role keeps one profile per declared port, `homelab-infra-<name>-port<N>`,
preserves the port's other settings, omits FEC fields the switch rejects (`-39950`) and never
changes the shared All profile. The model has no port disable; unused lab ports get explicit
membership and PVID with PoE off.

**Guard.** After adoption, a record whose management VLAN still differs stops the run before
any switch setting or port write. Every later run refuses, before any write, a record
management VLAN other than the network holding the entry's `address`, a different
management address, and a change that would move management on a port that carries it. A
controller network for the management VLAN with another gateway refuses the adoption.

Confirmed on the lab (SG2210XMP-M2 1.0.27, controller 6.3.0.112): a factory switch prepared
as above was adopted by the job, moved to the management VLAN, had its ports set, and a second
apply and a check both reported no change.

**Moving between modes.** When the configured mode differs from how the switch is managed and
the run lacks `confirm_mode_change=true`, the job lists the steps, changes nothing and fails;
this comes before any adoption. With it, a move to the controller adopts as above. A move to
`standalone` has the controller forget the switch (which resets it to factory defaults), waits
up to `rejoin_seconds` (default 600) for the runner's login to work on its management address,
then applies the standalone configuration. If it does not answer, the job fails and says the
switch is at factory defaults: bring it back as in
[The network first](../../../README.md#the-network-first), then run the job in `apply`.
`gate/test-network-omada-controller.py` covers adoption, the difference report and the
refusals against a fake controller (`gate/fake_omada_controller.py`).

## Access points (`type: ap`)

A standalone EAP such as the EAP615-Wall. `tasks/reconcile.yml` routes by `type`: `switch`
(default) to `reconcile-switch.yml`, `ap` to `reconcile-ap.yml`; any other value stops in
`tasks/access.yml`. `tasks/login.yml` keeps the switch's shared SSH key login and gives an AP its
`username` and `password` instead. A switch retains that administrator password alongside
its key so controller adoption can authenticate to the device.

**Interface.** The role drives the AP's standalone web interface over HTTPS (`https_port`,
default 443; port 80 only redirects) and not its SSH CLI, which stays off. It is the interface
the AP's own pages use, confirmed on an EAP615-Wall (firmware 1.5.4): a form POST to `/` logs
in (the password is the upper-case hex MD5) and sets a JSESSIONID cookie, every later request
needs a `Referer`, reads are `data/<page>.json?operation=read` and writes are form POSTs keyed
by the page form's own field names, which can differ from the read keys (a radio reads `status`
but is written `wireless-bset-status`; a write under the wrong name succeeds and changes
nothing), so each write is read back. Each radio (`radioID` 0 is 2.4 GHz, 1 is 5 GHz) has its
own SSID list; an SSID on two bands is one entry on each, and its VLAN is the entry's `vlanid`.
After a write the AP answers with a `timeout` envelope or drops the connection for a while, so
the client waits and asks again, and never repeats a write it cannot see the result of.
`access.yml` therefore opens only `https_port`. The AP's self-signed certificate is pinned: by
the entry's `tls_fingerprint` (SHA-256), else recorded on first contact in
`$LAB_STATE_DIR/network-devices/omada-ap-tls`, and a different certificate stops the run before
anything is sent. Its web interface cannot rename it, so `identity` that differs is listed by
check and refused by apply.

**Check** logs in, reads the device name, bands, WPA3 support, radios and SSIDs, and lists each
difference (name, a radio to switch, an SSID to add, change or remove, a passphrase that differs
or is to be generated); it changes nothing. **Apply** removes, then adds and changes SSIDs, then
switches each radio an SSID's bands use on and every other radio off (an entry without `ssids`
leaves radios alone), reads the AP back and fails if it still differs. The AP has no WPA3-only
mode, so `security: wpa3` is refused; `wpa2-wpa3` is its WPA2/WPA3 personal mode. Passphrases live in the Vaultwarden item (see
[secrets](../../vars/contract/secrets.md)); a check generates none.

**Guard.** The script has no request that sets the management VLAN or address, so a run
cannot cut the runner off; an AP that reports a controller is refused unchanged (forget it
there or reset it). `bootstrap.yml` for an AP sets the `admin`/`admin` login to the seed
file's (through `data/forceChpwd.json` on a factory unit, through the account page otherwise;
the AP refuses the password `admin`) and refuses any other login. It also switches on the AP's
Layer 3 accessibility (`webserver` page, default off): until then the AP answers only its own
subnet and the runner, on another VLAN, times out. Run it from a machine on the AP's subnet. The gate covers this against `gate/fake_omada_ap.py`.

### An AP under the controller

`mode: controller` routes the AP through `reconcile-ap-controller.yml`, which runs
`files/omada_ctl.py` (its AP half is `omada_ctl_ap.py`) as for a switch; the passphrases come
from the same Vaultwarden fields as in standalone mode.

**How the AP learns the controller.** As for the switch, the job gives the AP the
controller's inform URL, the bare `controller_address`, which the AP's `controllerSetting` page
takes (`omada_ap.py inform`, using its own login). It does not rely on DHCP option 138 or
Omada discovery: those need the lab's DHCP server or the AP's L2 segment to be set up for them
and cannot be checked from config, while the inform URL comes from the entry.

**Check** lists each difference between the controller's name and SSIDs for the AP and the
entry (the SSID's VLAN is its network's `vlan`) and sends no write; for an AP not yet adopted
it lists the steps. **Apply** informs, adopts, then sets the name and SSIDs and reads them back.
Radios are the controller's. The SSIDs live in a WLAN group the job owns for this AP (`homelab-infra <name>`), created and assigned to the AP on apply; a group other APs use, such as Default, is never changed. A second run changes nothing.

**Guards.** The job writes no management VLAN or address: `management` is refused, an AP whose
record in the controller tags a management VLAN other than that of the network holding its
`address` (`mvlanSetting` mode 1, else the flat `mvlanEnable`) is refused, and an adopted AP the controller reports at another address is refused. An AP
that another controller holds (any other `controller` the config's network devices name) is
refused with that controller's name, changing nothing.

**Moving between modes.** As for a switch, without `confirm_mode_change=true` the job lists the
steps, changes nothing and fails. To `standalone`, the controller forgets the AP (factory
defaults) and the job drops the AP's recorded certificate. A factory AP takes its address by DHCP
and serves its web interface only to its own network, so the job first reserves the AP's `address`
for its MAC (the entry's `mac`, else the one the controller holds, read before the forget, so a
failed reservation leaves the AP managed) on the lab's router
(`tasks/firewall/opnsense-dhcp-reservation.yml`: the router's Kea service is seeded at install and
this is the only live write to it. It writes only what it owns: a reservation described
`homelab-infra <name>`, a pool-less subnet only when Kea has none for the network, and the
network's interface in Kea's interface list. A reservation it does not own that holds the MAC or
the address stops the run, named; Kea disabled stops it too, and it never turns Kea on. A check run
reports the reservation it would add and writes nothing), then (`reconcile-ap-rebootstrap.yml`) runs `omada_ap.py
bootstrap` from the host the entry's `bootstrap_from` names, retrying for `rejoin_seconds`. That
sets the runner's login from the device's Vaultwarden item and switches on Layer 3 access, so the
runner reaches the AP afterwards and applies the standalone config. Without `bootstrap_from` the
runner tries itself, which works only on the AP's own network. A run that failed after the forget
is finished by the next apply, with or without `bootstrap_from`, because an entry that names its
controller and finds the AP no longer adopted bootstraps it first (`gate/test-omada-ap-recovery.py`).

**An AP that does not answer after it leaves the controller:** the job fails and says the AP is
at factory defaults. Check that it has power and a link on its untagged network, that the router's
lease list shows the reservation for `address`, and that `bootstrap_from` is on its network; if it
still does not answer, reset it with its button and run the job again in apply.
`gate/test-network-omada-controller-ap.py` covers adoption, the difference report and the
refusals against `gate/fake_omada_controller_ap.py`.

**Confirmed on the lab (EAP615-Wall 1.5.4, controller 6.3.0.112).** The AP's `controllerSetting`
page is read and written with POST (a GET is a 404) and takes `controllerUrl` (host only), `dPort`,
`mPort` and `omadacId`; the AP then sends discovery to UDP 29810 every ten seconds, and the
controller lists it with `statusCategory` 2 (`status` 20, site `PENDING-SITE`), connected is
`statusCategory` 1. The AP reports a controller manages it with `managedMode.json` `errCode` 200.
Adopting needs the device's own login in the body (`mac`, `username`, `password`). An AP's group is
`wlanId` on its `eaps` record (read and PATCH). An SSID POST needs `rateLimit`, `macFilterEnable`
and `wlanScheduleEnable` besides `vlanEnable` and `vlanId`, and the result key is `ssidId`; one SSID
cannot be read alone, so the job reads the list. A device with `mvlanSetting.mode` 0 has no
management VLAN of its own. A factory AP refuses web logins from other subnets (Layer 3 access is
off), so returning an AP to standalone from the runner works only where the runner shares the AP's
subnet or the AP was bootstrapped before it joined the controller.
