"""Controller implementation of tasks/register-secret.yml.

Hands secret values to the homelab output callback without putting them in the task
result: every enabled callback gets its own copy of a result, so a value in it (as a
fact or otherwise) would reach a callback that does not mask. The callback opens an
in-memory datagram socket pair before any worker forks and names the sending end in
HOMELABINFRA_MASK_CHANNEL as `<callback pid>:<fd>`. This plugin runs in a worker that
process forked, and sends each value as one datagram; the callback drains them before it
prints anything. Nothing is written to disk, so a cancelled run leaves no copy behind.
The result carries only a count.

`shaped` takes authored configuration (mappings and lists) and adds only the values under
credential-shaped keys, as scripts/secret-shape.py names them, so masking the file does
not blank its ordinary words and numbers. A key that ends in a descriptor (DESCRIPTOR,
such as `api_token_name` or `api_key_env`) names or locates a credential rather than
holding one, and only string values count.

Under any other stdout callback there is no channel and nothing masks output, so the
task registers nothing and says so.
"""

import importlib.util
import os
import re
import socket
import stat
from pathlib import Path

from ansible.plugins.action import ActionBase

CHANNEL_ENV = "HOMELABINFRA_MASK_CHANNEL"
# Matches _CHANNEL_MAX in callback_plugins/homelab.py.
CHANNEL_MAX = 65536
DESCRIPTOR = re.compile(
    r"_(name|names|id|env|field|fields|path|file|dir|url|host|port|user|username|provider|"
    r"enabled|type|length|ttl|expires)$", re.I)


def channel_fd():
    """The inherited sending end, only when this worker's parent opened it."""
    owner, _, fd = os.environ.get(CHANNEL_ENV, "").partition(":")
    if not (owner.isdigit() and fd.isdigit()) or int(owner) != os.getppid():
        return None
    try:
        if not stat.S_ISSOCK(os.fstat(int(fd)).st_mode):
            return None
    except OSError:
        return None
    return int(fd)


def secret_key():
    """secret_key() from scripts/secret-shape.py, the one home of the credential key rule."""
    path = Path(__file__).resolve().parent.parent / "scripts" / "secret-shape.py"
    spec = importlib.util.spec_from_file_location("homelab_secret_shape", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.secret_key


def shaped_leaves(value, is_secret):
    """The leaves of `value` that sit under a credential-shaped mapping key."""
    if isinstance(value, dict):
        for key, item in value.items():
            if is_secret(key) and not DESCRIPTOR.search(str(key)):
                yield from leaves(item)
            else:
                yield from shaped_leaves(item, is_secret)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from shaped_leaves(item, is_secret)


def leaves(value):
    """Every string or number inside nested lists and mappings (mapping keys are not values)."""
    if isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from leaves(item)
    elif isinstance(value, (str, bytes)):
        yield value


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _requires_connection = False

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        values = self._task.args.get("values")
        if values is None:
            values = []
        elif not isinstance(values, (list, tuple)):
            values = [values]
        # A nested list or mapping contributes its string leaves; a plain item is itself.
        flat = []
        for item in values:
            flat.extend(leaves(item) if isinstance(item, (dict, list, tuple)) else [item])
        shaped = self._task.args.get("shaped")
        if shaped:
            flat.extend(shaped_leaves(shaped, secret_key()))
        values = [str(value) for value in flat if value is not None and str(value)]

        fd = channel_fd()
        if fd is None:
            return {**result, "changed": False, "registered": 0,
                    "msg": "no masking output callback is active; nothing registered"}
        payloads = [value.encode("utf-8") for value in values]
        if any(len(payload) > CHANNEL_MAX for payload in payloads):
            return {**result, "failed": True,
                    "msg": "a secret longer than %d bytes cannot be registered for masking"
                           % CHANNEL_MAX}
        channel = socket.socket(fileno=os.dup(fd))
        try:
            # The callback drains the channel continuously, so a full queue clears
            # quickly; the timeout only stops a run that has lost its callback.
            channel.settimeout(60)
            for payload in payloads:
                # A datagram arrives whole or not at all; anything else fails the task.
                if channel.send(payload) != len(payload):
                    raise OSError("the masking channel accepted part of a value")
        except OSError as error:
            return {**result, "failed": True,
                    "msg": "could not register secrets for masking: %s" % error}
        finally:
            channel.close()
        return {**result, "changed": False, "registered": len(values)}
