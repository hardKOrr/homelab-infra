# Home Assistant coordinator setup, run by tasks/coordinator.yml inside Home Assistant's own
# Python (standard library only): create the ZHA integration on the coordinator's network
# serial port and, when asked, the OpenThread Border Router integration on the coordinator's
# own border router, through the REST config flows. An integration that already exists is
# left as it is.
#
# stdin: {"username", "password", "zha_path": "socket://host:6638" | "", "otbr_url": "" | "http://host:8080"}
#        and, for the gate only, "base" and "poll_seconds".
# stdout: one JSON line {"onboarded_by_us": bool, "entries": {"zha": state, "otbr": state},
#         "notes": [...]}, or {"error": str}. It always exits 0, because the caller hides this
#         command's result (stdin holds the password); no error text carries the password.
#
# A fresh instance (onboarding's user step not done) gets the owner `username` first, so the
# flows have a login; an instance that has users signs in with it, and fails when it cannot.
import json
import sys
import time
import base64
import os
import socket
import struct
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8123"
# A ZHA entry whose stored network no longer matches the radio (a restore brought back an older
# zigbee.db) is repaired through its options flow, which writes the stored backup to the radio.
MENU_PREFERENCE = ["intent_reconfigure", "migration_strategy_recommended", "setup_strategy_advanced",
                   "choose_automatic_backup",
                   "form_new_network", "form_initial_network", "reuse_settings"]
# Values for the ZHA flow's form fields, by field name.
ZHA_FIELDS = {"path": "Enter Manually", "radio_type": "ezsp", "baudrate": 115200,
              "flow_control": "none"}
MAX_STEPS = 24
LOAD_SECONDS = 180
FLOW_SECONDS = 300


def call(url, body=None, auth=None, form=False):
    data = None
    headers = {}
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + auth
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode() or "null")
    except urllib.error.HTTPError as refused:
        refused.detail = refused.read().decode(errors="replace")[:300]
        raise


def token_from_code(base, code):
    return call(base + "/auth/token", {"grant_type": "authorization_code", "code": code,
                                       "client_id": base + "/"}, form=True)["access_token"]


def sign_in(base, req):
    client = base + "/"
    flow = call(base + "/auth/login_flow", {"client_id": client, "handler": ["homeassistant", None],
                                            "redirect_uri": client})
    try:
        step = call(base + "/auth/login_flow/" + flow["flow_id"], {
            "client_id": client, "username": req["username"], "password": req["password"]})
    except urllib.error.HTTPError:
        step = {}
    if step.get("type") != "create_entry":
        sys.exit("Home Assistant refused the login %s: store its password in the Vaultwarden "
                 "item homelab-infra/apps/<instance>-integrations, or add the integrations "
                 "by hand" % req["username"])
    return token_from_code(base, step["result"])


def pick(field, value):
    """A select field takes one of its options; ZHA's radio types are long labels that start
    with the short name, so a short name picks the option it begins."""
    options = [o[0] if isinstance(o, (list, tuple)) else o for o in field.get("options") or []]
    if not options or value in options:
        return value
    found = [o for o in options if str(o).lower().startswith(str(value).lower())]
    return found[0] if found else value


def ws_commands(base, token, commands):
    """Send websocket commands as the signed-in user (stdlib only) and return their results."""
    host, port = urllib.parse.urlsplit(base).netloc.partition(":")[::2]
    sock = socket.create_connection((host, int(port or 80)), timeout=30)
    sock.sendall(("GET /api/websocket HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
                  "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                  % (host, base64.b64encode(os.urandom(16)).decode())).encode())
    def read(size):
        data = sock.recv(size)
        if not data:  # the peer closed: recv would return at once, forever
            raise ConnectionError("Home Assistant closed the websocket connection")
        return data

    buffer = b""
    while b"\r\n\r\n" not in buffer:
        buffer += read(4096)
    head, buffer = buffer.split(b"\r\n\r\n", 1)
    if b" 101 " not in head.split(b"\r\n", 1)[0]:
        raise ConnectionError("Home Assistant refused the websocket upgrade")

    def take(count):
        nonlocal buffer
        while len(buffer) < count:
            buffer += read(65536)
        data, buffer = buffer[:count], buffer[count:]
        return data

    def receive():
        text = b""
        while True:
            head = take(2)
            size = head[1] & 0x7F
            size = struct.unpack(">H", take(2))[0] if size == 126 else (
                struct.unpack(">Q", take(8))[0] if size == 127 else size)
            data = take(size)
            if head[0] & 0x0F == 8:
                raise ConnectionError("Home Assistant closed the websocket session")
            if head[0] & 0x0F in (1, 0):
                text += data
                if head[0] & 0x80:
                    return json.loads(text.decode())

    def send(message):
        data = json.dumps(message).encode()
        mask = os.urandom(4)
        size = len(data)
        head = bytes([0x81]) + (bytes([0x80 | size]) if size < 126
                                else bytes([0x80 | 126]) + struct.pack(">H", size))
        sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    receive()  # auth_required
    send({"type": "auth", "access_token": token})
    if receive().get("type") != "auth_ok":
        sys.exit("Home Assistant refused the websocket login")
    results = []
    for number, command in enumerate(commands, 1):
        send(dict(command, id=number))
        reply = receive()
        while reply.get("id") != number:
            reply = receive()
        results.append(reply)
    sock.close()
    return results


def promote_http_config(base, token, notes):
    """Home Assistant keeps the YAML http block as a trial that reverts after five minutes
    unless confirmed; confirm it, so the reverse proxies stay trusted."""
    state = ws_commands(base, token, [{"type": "http/config"}])[0].get("result") or {}
    if state.get("pending") is not None and not state["pending"].get("error"):
        ws_commands(base, token, [{"type": "http/config/promote"}])
        notes.append("http config promoted")


def answer(step, fields, notes):
    """The body for one flow step, or exit when the flow asks something unknown."""
    if step["type"] == "menu":
        options = step.get("menu_options") or []
        options = list(options.keys()) if isinstance(options, dict) else list(options)
        for wanted in MENU_PREFERENCE:
            if wanted in options:
                return {"next_step_id": wanted}
        sys.exit("flow step %s offers %s" % (step.get("step_id"), options))
    body = {}
    for field in step.get("data_schema") or []:
        name = field["name"]
        if name not in fields:
            if field.get("required"):
                sys.exit("flow step %s asks for %s" % (step.get("step_id"), name))
            continue
        body[name] = pick(field, fields[name])
    notes.append("step %s: %s" % (step.get("step_id"), sorted(body)))
    return body


def run_flow(base, auth, handler, fields, notes, options=False):
    root = base + "/api/config/config_entries/" + ("options/flow" if options else "flow")
    step = call(root, {"handler": handler, "show_advanced_options": True}, auth)
    deadline = time.monotonic() + FLOW_SECONDS
    for _ in range(MAX_STEPS):
        while step["type"] == "progress" and time.monotonic() < deadline:
            time.sleep(3)  # e.g. ZHA forming a new network
            step = call(root + "/" + step["flow_id"], auth=auth)
        if step["type"] in ("create_entry", "abort"):
            return step
        step = call(root + "/" + step["flow_id"], answer(step, fields, notes), auth)
        if step.get("errors"):
            sys.exit("%s flow step %s: %s" % (handler, step.get("step_id"), step["errors"]))
    sys.exit("%s flow did not finish in %d steps (at %s %s; answered %s)"
             % (handler, MAX_STEPS, step.get("type"), step.get("step_id"), notes))


def main():
    req = json.loads(sys.stdin.read())
    base = req.get("base", BASE)
    poll = req.get("poll_seconds", 3)
    out = {"onboarded_by_us": False, "entries": {}, "notes": []}
    try:
        steps = call(base + "/api/onboarding") or []
    except urllib.error.HTTPError:
        steps = []
    if all(s.get("done") for s in steps if s.get("step") == "user"):
        token = sign_in(base, req)
    else:
        created = call(base + "/api/onboarding/users", {
            "client_id": base + "/", "name": req["username"], "language": "en",
            "username": req["username"], "password": req["password"]})
        token = token_from_code(base, created["auth_code"])
        out["onboarded_by_us"] = True

    promote_http_config(base, token, out["notes"])

    def entries():
        return call(base + "/api/config/config_entries/entry", auth=token)

    wanted = {}
    if req.get("zha_path"):
        wanted["zha"] = ("zha", dict(ZHA_FIELDS, path=req["zha_path"]))
    if req.get("otbr_url"):
        wanted["otbr"] = ("otbr", {"url": req["otbr_url"]})
    if req.get("mqtt", {}).get("instance"):
        mqtt = req["mqtt"]
        wanted["mqtt"] = ("mqtt", {"broker": mqtt["host"], "port": mqtt["port"],
                                   "username": mqtt["username"], "password": mqtt["password"],
                                   "protocol": "3.1.1", "other_settings": {"transport": "tcp",
                                   "set_client_cert": False, "set_ca_cert": "off"}})
    for domain, fields in wanted.values():
        options = False
        have = [e for e in entries() if e["domain"] == domain]
        if have and domain == "zha" and have[0]["state"] == "setup_error":
            out["notes"].append("zha restored from its stored backup")
            options = True
            done = run_flow(base, token, have[0]["entry_id"], fields, out["notes"], options=True)
        elif have and domain == "mqtt":
            continue  # An existing MQTT integration belongs to the operator, in every state.
        elif have and have[0]["state"] == "not_loaded":
            call(base + "/api/config/config_entries/entry/%s/reload" % have[0]["entry_id"], {}, token)
            continue
        elif not have:
            done = run_flow(base, token, domain, fields, out["notes"])
        else:
            continue
        if done["type"] != "create_entry" and not (options and done["type"] == "abort"):
            sys.exit("%s flow ended with %s: %s" % (domain, done["type"], done.get("reason")))
        if options:  # the options flow unloaded the entry; a reload is harmless when it is back
            call(base + "/api/config/config_entries/entry/%s/reload" % have[0]["entry_id"], {}, token)
    deadline = time.monotonic() + LOAD_SECONDS
    while True:
        found = {e["domain"]: e["state"] for e in entries()}
        out["entries"] = {k: found.get(domain, "missing") for k, (domain, _) in wanted.items()}
        if all(v == "loaded" for v in out["entries"].values()) or time.monotonic() > deadline:
            break
        time.sleep(poll)
    print(json.dumps(out))


try:
    main()
except SystemExit as stop:
    print(json.dumps({"error": str(stop.code)}))
except Exception as failure:  # reported, not raised: see the header
    print(json.dumps({"error": "%s: %s %s" % (type(failure).__name__, failure,
                                              getattr(failure, "detail", ""))}))
