"""Initialize a factory switch administrator with the stored login, sharing AP HTTPS pins.

Called by omada_ap.py bootstrap for type switch. Firmware 1.0.27 uses JSON bodies, while
AP pages use forms. Never change an initialized device whose login is not the stored one.
"""
import json


def bootstrap(client, login, result):
    from omada_ap import DeviceError

    client.secrets.append(login["password"])

    def call(page, data):
        code, _, body = client._http("POST", "/data/" + page + ".json", data, json_body=True)
        value = json.loads(body)
        if code != 200 or not value.get("success"):
            raise DeviceError("switch administrator initialization was rejected")
        return value

    initial = call("setInitUser", {"operation": "read"})
    if initial.get("initUserNeedSet") == 1:
        defaults = call("login", {"operation": "read"}).get("data") or {}
        call("defPwdChange", {"operation": "write", "newUser": login["username"],
                              "newPwd": login["password"], "privacyPolicy": 0, "autoCheck": 0,
                              "_tid_": defaults.get("_tid_", ""), "usrLvl": defaults.get("usrLvl", "")})
        if call("setInitUser", {"operation": "read"}).get("initUserNeedSet") != 0:
            raise DeviceError("switch administrator initialization did not persist")
        result["status"] = "applied"
        result["changes"].append("initialize the switch administrator with the stored login")
    elif initial.get("initUserNeedSet") != 0:
        raise DeviceError("switch did not report its administrator initialization state")
    session = call("login", {"operation": "write", "username": login["username"],
                             "password": login["password"]}).get("data") or {}
    if not session.get("_tid_") or "usrLvl" not in session:
        raise PermissionError("the initialized switch does not accept its stored administrator login")
