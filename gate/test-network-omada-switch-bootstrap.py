#!/usr/bin/env python3
"""Regression for #1209: factory SG2210XMP-M2 needs HTTPS administrator creation.

Uses the AP transport seam: JSON initialization, verified stored login, no foreign-login
replacement, no other switch settings written. AP's HTTPS/pin integration has its own suite.
"""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT
sys.path.insert(0, str(ROOT / "ansible/roles/network-omada/files"))
from omada_switch_bootstrap import bootstrap


class Device:
    def __init__(self, initialized=False, accepts=True):
        self.initialized, self.accepts = initialized, accepts
        self.secrets, self.writes = [], []

    def _http(self, method, path, data, json_body=False):
        assert method == "POST" and json_body
        if path.endswith("setInitUser.json"):
            value = {"success": True, "initUserNeedSet": 0 if self.initialized else 1}
        elif path.endswith("defPwdChange.json"):
            assert data["newUser"] == "admin" and data["newPwd"] == "stored-login"
            self.initialized = True
            self.writes.append(path)
            value = {"success": True}
        else:
            assert path.endswith("login.json")
            if data["operation"] == "write":
                assert data["username"] == "admin" and data["password"] == "stored-login"
            value = {"success": True, "data": {"_tid_": "session", "usrLvl": "admin"} if self.accepts else {}}
        return 200, {}, json.dumps(value)


for initialized in (False, True):
    device = Device(initialized)
    result = {"changes": [], "status": "unchanged"}
    bootstrap(device, {"username": "admin", "password": "stored-login"}, result)
    assert len(device.writes) == (0 if initialized else 1)
    assert result["status"] == ("unchanged" if initialized else "applied")
device = Device(initialized=True, accepts=False)
try:
    bootstrap(device, {"username": "admin", "password": "stored-login"}, {})
except PermissionError:
    assert not device.writes
else:
    raise AssertionError("foreign administrator was accepted")
print("switch bootstrap: ok")
