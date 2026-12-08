# SMLIGHT SLZB coordinators

The `slzb` kind of [`network_devices`](../../vars/contract/network-devices.md), for an
SLZB-MR3U. The shared [network device job](../../playbooks/network/devices.yml) reaches it
through `tasks/access.yml` (the HTTP port), `tasks/login.yml` (the optional web login),
`tasks/reconcile.yml` (the difference report and the changes) and `tasks/bootstrap.yml` (no key to install).
`files/slzb.py` calls the coordinator's HTTP API and `files/slzb_model.py` holds the desired
state and the difference.

**Check** reads `/ha_info` and the network page and lists each difference: the reported
address against the entry, DHCP, the installed against the pinned SLZB-OS version (always
printed in the notes), and the mode of each radio the entry declares. It sends no request
that changes the coordinator.

**Apply** installs the pinned SLZB-OS release first, from the vendor catalog the coordinator
downloads it from, then each radio mode. A Thread radio whose firmware already supports the
border router is switched with the API's radio-mode call; any other change flashes the
catalog's production firmware for that mode. Each step waits for the coordinator to answer
again, and the run fails when it still differs afterwards. A second apply changes nothing.

**Refusals.** The coordinator's address is the runner's path to it, so a reported address that
differs from the entry, or static ethernet addressing, stops the run before any change.

The API calls are the ones SLZB-OS's own web interface makes: `/ha_info`,
`/api2?action=0&page=N` (values in the `respValuesArr` header), `action=8` (OS update),
`action=6` (flash a radio), `action=16` (radio mode) and `action=4&cmd=3` (reboot). The
[pinned release](defaults/main.yml) is the newest stable one that carries the border router.
