#!/usr/bin/env python3
"""Prove a dump-container restart failure runs the provider's notify command and keeps the helper nonzero."""

import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

notifications = []


def restart_api_unavailable(request, **kwargs):
    raise RuntimeError("restart API unavailable")


def notify_command(argv, **kwargs):
    notifications.append(argv)
    return MagicMock()


with patch.dict("os.environ", {"POD_NAMESPACE": "app-test",
                              "K8S_RECOVERY_DEPLOYMENTS": '["app", "worker"]',
                              "NOTIFY_COMMAND": "provider-command"}), \
        patch.object(sys, "argv", ["kubernetes-recovery-scale.py", "start"]), \
        patch("builtins.open", mock_open(read_data="fixture-token")), \
        patch("ssl.create_default_context"), \
        patch("subprocess.run", side_effect=notify_command), \
        patch("urllib.request.urlopen", side_effect=restart_api_unavailable):
    try:
        runpy.run_path(str(ROOT / "ansible/scripts/kubernetes-recovery-scale.py"),
                       run_name="__main__")
    except SystemExit as result:
        assert result.code == 1
    else:
        raise AssertionError("Restart failure must exit nonzero")
assert len(notifications) == 1
argv = notifications[0]
assert argv[:4] == ["sh", "-c", "provider-command", "lab-notify"]
assert "app, worker" in argv[5] and "restart API unavailable" in argv[5]
print("Dump restart failure: nonzero exit and notify command naming Deployments")
