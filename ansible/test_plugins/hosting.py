"""Jinja tests that classify how an app's guest is hosted.

`app_config is disk_appliance` is the one definition of a preinstalled-disk appliance
(OPNsense): a guest with no cloud-init, SSH or guest-agent contract. Backup, restore,
removal, route rebuilds and Lab Status all ask this instead of repeating the condition.
"""
from __future__ import annotations


def disk_appliance(app_config):
    config = app_config if isinstance(app_config, dict) else {}
    proxmox = config.get("proxmox") or {}
    return bool(proxmox.get("installer"))


class TestModule:
    def tests(self):
        return {"disk_appliance": disk_appliance}
