"""Validate instance identifiers used in config paths and Proxmox tags."""

import re


INSTANCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def valid_instance_name(value):
    return isinstance(value, str) and INSTANCE_NAME.fullmatch(value) is not None


class TestModule:
    def tests(self):
        return {"valid_instance_name": valid_instance_name}
