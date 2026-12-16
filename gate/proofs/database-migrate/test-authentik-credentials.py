#!/usr/bin/env python3
"""Execute the imported-database credential reset against Authentik's PasswordDevice API.

The #1358 live run found User.set_password raises NotImplementedError in 2026.11.
The fake user deliberately has no password setter; the actual role script must use the
password device and preserve the imported canary account while restoring the SSO login.
"""
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import yaml
from jinja2 import Environment

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

steps = yaml.safe_load((ROOT / "ansible/roles/authentik/tasks/migrate-credentials.yml").read_text())
script = steps[1]["block"][0]["ansible.builtin.command"]["stdin"]
env = Environment()
env.filters["to_json"] = json.dumps
script = env.from_string(script).render(authentik_admin_user="akadmin")
admin = SimpleNamespace(is_active=False, save=Mock())
canary = SimpleNamespace(password="source-password", is_active=True)
users = Mock()
users.get.return_value = admin
tokens = Mock()
password_device = Mock()
models = ModuleType("authentik.core.models")
models.User = SimpleNamespace(objects=users)
models.Token = SimpleNamespace(objects=tokens)
models.TokenIntents = SimpleNamespace(INTENT_API="api")
passwords = ModuleType("authentik.stages.password.models")
passwords.PasswordDevice = password_device
with patch.dict(sys.modules, {models.__name__: models, passwords.__name__: passwords}), \
     patch.dict(os.environ, {"AUTHENTIK_BOOTSTRAP_PASSWORD": "target-test-password",
                             "AUTHENTIK_BOOTSTRAP_TOKEN": "target-test-token"}):
    exec(compile(script, "migrate-credentials", "exec"), {})
users.get.assert_called_once_with(username="akadmin")
password_device.set_password.assert_called_once_with(admin, "target-test-password")
assert admin.is_active
admin.save.assert_called_once()
tokens.filter.assert_called_once_with(identifier="authentik-bootstrap-token")
tokens.filter.return_value.exclude.assert_called_once_with(user=admin)
tokens.filter.return_value.exclude.return_value.delete.assert_called_once()
args = tokens.update_or_create.call_args.kwargs
assert args["identifier"] == "authentik-bootstrap-token"
assert args["defaults"]["user"] is admin
assert args["defaults"]["key"] == "target-test-token"
assert args["defaults"]["intent"] == "api" and not args["defaults"]["expiring"]
assert canary.password == "source-password" and canary.is_active
print("authentik migration credentials: PasswordDevice and target API token PASS")
