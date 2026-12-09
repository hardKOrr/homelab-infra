#!/usr/bin/env python3
"""Prove a dump-container restart failure notifies and keeps the helper nonzero."""

import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

notifications = []


def request_failed_or_notify(request, **kwargs):
    if request.full_url.startswith("https://notify.example.test/"):
        notifications.append(request)
        return MagicMock()
    raise RuntimeError("restart API unavailable")


with patch.dict("os.environ", {"POD_NAMESPACE": "app-test",
                              "K8S_RECOVERY_DEPLOYMENTS": '["app", "worker"]',
                              "NTFY_URL": "https://notify.example.test/topic"}), \
        patch.object(sys, "argv", ["kubernetes-recovery-scale.py", "start"]), \
        patch("builtins.open", mock_open(read_data="fixture-token")), \
        patch("ssl.create_default_context"), \
        patch("urllib.request.urlopen", side_effect=request_failed_or_notify):
    try:
        runpy.run_path(str(ROOT / "ansible/scripts/kubernetes-recovery-scale.py"),
                       run_name="__main__")
    except SystemExit as result:
        assert result.code == 1
    else:
        raise AssertionError("Restart failure must exit nonzero")
assert len(notifications) == 1
assert b"app, worker" in notifications[0].data
assert b"restart API unavailable" in notifications[0].data
print("Dump restart failure: nonzero exit and notification naming Deployments")
