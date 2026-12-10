#!/usr/bin/env python3
"""Create the Omada Controller's owner login, or check that it works.

Usage: OMADA_URL=https://localhost:8043 OMADA_USER=... OMADA_PASSWORD=... \
       [OMADA_NAME=... OMADA_SETUP_PATH=/anon/setup OMADA_TIMEZONE=UTC] omada-controller-setup.py

Reads GET /api/info for the controller id and whether first-run setup is done. A
controller that is not set up gets one POST to <url>/<id>/api/v2<OMADA_SETUP_PATH> that
creates the owner; then, and on a set-up controller, POST <url>/<id>/api/v2/login must
accept the login. Prints `created` when it created the owner, `present` otherwise, and
never prints the password. Exits 1 when the login is refused.

`omada-controller-setup.py canary create|verify|fresh|delete <name>` is the recovery drill's
canary: a site called <name>, written, required, required absent or removed, through the
logged-in session.
"""
import json
import os
import ssl
import sys
import time
import http.cookiejar
import urllib.error
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE  # the controller serves a certificate it made itself


JAR = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(JAR), urllib.request.HTTPSHandler(context=CTX))
HEADERS = {"Content-Type": "application/json"}


def call(url, body=None, method=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=HEADERS, method=method)
    try:
        with OPENER.open(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


def ok(status, reply):
    return status == 200 and reply.get("errorCode", -1) == 0


def canary(api, action, name):
    """Act on the canary site <name> with a logged-in session; return the exit code."""
    status, listing = call(api + "/sites?currentPage=1&currentPageSize=100")
    sites = listing.get("result", {}).get("data")
    if not ok(status, listing) or not isinstance(sites, list):
        print(f"listing the sites failed: HTTP {status}, errorCode {listing.get('errorCode')}",
              file=sys.stderr)
        return 1
    found = [s for s in sites if s.get("name") == name]
    if action == "create" and not found:
        status, reply = call(api + "/sites", {"name": name, "region": "United States",
                                              "timeZone": "UTC", "scenario": "Home"})
        if not ok(status, reply):
            print(f"creating the canary site failed: HTTP {status}, "
                  f"errorCode {reply.get('errorCode')}", file=sys.stderr)
            return 1
    elif action in ("create", "verify") and not found:
        print(f"the canary site {name} is missing", file=sys.stderr)
        return 1
    elif action == "fresh" and found:
        print(f"the canary site {name} exists on a fresh install", file=sys.stderr)
        return 1
    elif action == "delete" and found:
        status, reply = call(f"{api}/sites/{found[0]['id']}", method="DELETE")
        if not ok(status, reply):
            print(f"deleting the canary site failed: HTTP {status}, "
                  f"errorCode {reply.get('errorCode')}", file=sys.stderr)
            return 1
    return 0


def main():
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return 0
    base = os.environ["OMADA_URL"].rstrip("/")
    user, password = os.environ["OMADA_USER"], os.environ["OMADA_PASSWORD"]
    status, info = call(base + "/api/info")
    result = info.get("result", {})
    cid = result.get("omadacId")
    if status != 200 or not cid:
        print("the controller's /api/info gave no controller id", file=sys.stderr)
        return 1
    api = f"{base}/{cid}/api/v2"
    created = False
    if not result.get("configured", True):
        status, reply = call(api + os.environ.get("OMADA_SETUP_PATH", "/anon/setup"), {
            "name": os.environ.get("OMADA_NAME", "omada"),
            "username": user, "password": password,
            "timezone": os.environ.get("OMADA_TIMEZONE", "UTC"),
        })
        if status != 200 or reply.get("errorCode", 0) != 0:
            print(f"first-run setup refused: HTTP {status}, errorCode {reply.get('errorCode')}",
                  file=sys.stderr)
            return 1
        created = True
    for _ in range(12):
        status, reply = call(api + "/login", {"username": user, "password": password})
        if status == 200 and reply.get("errorCode", -1) == 0:
            HEADERS["Csrf-Token"] = reply.get("result", {}).get("token", "")
            if sys.argv[1:2] == ["canary"]:
                return canary(api, sys.argv[2], sys.argv[3])
            print("created" if created else "present")
            return 0
        time.sleep(5)
    print(f"the stored admin login is refused: HTTP {status}, errorCode {reply.get('errorCode')}",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
