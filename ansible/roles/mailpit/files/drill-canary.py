"""Recovery canary: python3 - create|fresh|verify <drill-id> true|false, on the guest.

Mail goes in through SMTP with the stored login and is read back through the REST API, so a
restored database must hold the exact message. The final verify deletes it.
"""
import json
import os
import smtplib
import sys
import urllib.parse
import urllib.request
from email.message import EmailMessage

action, drill_id, final = sys.argv[1:4]
api = "http://127.0.0.1:%s/api/v1" % os.environ["UI_PORT"]
subject = "homelab-infra drill " + drill_id
body = "canary " + drill_id


def call(path, method="GET", data=None):
    req = urllib.request.Request(api + path, method=method,
                                 data=json.dumps(data).encode() if data else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = resp.read()
        return json.loads(payload) if payload and method != "DELETE" else None


def found():
    query = urllib.parse.quote('subject:"%s"' % subject)
    return call("/search?query=" + query)["messages"]


if action == "fresh":
    assert not found(), "canary message already present in a fresh instance"
elif action == "create":
    msg = EmailMessage()
    msg["From"] = "drill@lab.invalid"
    msg["To"] = "operator@lab.invalid"
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP("127.0.0.1", int(os.environ["SMTP_PORT"]), timeout=15) as smtp:
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)
if action in ("create", "verify"):
    messages = found()
    assert len(messages) == 1, "expected one canary message, found %d" % len(messages)
    full = call("/message/" + messages[0]["ID"])
    assert full["Subject"] == subject and full["Text"].strip() == body, "canary message changed"
    assert [a["Address"] for a in full["To"]] == ["operator@lab.invalid"]
    if final == "true":
        call("/messages", "DELETE", {"IDs": [messages[0]["ID"]]})
        assert not found(), "canary message remained after deletion"
print("mailpit canary %s ok" % action)
