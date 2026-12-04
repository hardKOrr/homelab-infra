"""Controller implementation of tasks/register-secret.yml.

Hands secret values to the homelab output callback without putting them in the task
result: every enabled callback gets its own copy of a result, so a value in it (as a
fact or otherwise) would reach a callback that does not mask. The callback creates a
private store and names it in HOMELABINFRA_MASK_STORE before any worker forks; this
plugin, running in a worker, appends each value there, and the callback reads the store
before it prints anything. The result carries only a count.

Under any other stdout callback there is no store and nothing masks output, so the task
registers nothing and says so.
"""

import json
import os

from ansible.plugins.action import ActionBase

STORE_ENV = "HOMELABINFRA_MASK_STORE"


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _requires_connection = False

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        values = self._task.args.get("values")
        if values is None:
            values = []
        elif isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
            values = [values]
        values = [str(value) for value in values if value is not None and str(value)]

        store = os.environ.get(STORE_ENV, "")
        if not store:
            return {**result, "changed": False, "registered": 0,
                    "msg": "no masking output callback is active; nothing registered"}
        # One write per call with O_APPEND, so parallel workers never interleave records.
        payload = "".join(json.dumps(value) + "\n" for value in values).encode("utf-8")
        try:
            fd = os.open(store, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
        except OSError as error:
            return {**result, "failed": True,
                    "msg": "could not register secrets for masking: %s" % error.strerror}
        return {**result, "changed": False, "registered": len(values)}
