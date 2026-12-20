import os
import smtplib

port = int(os.environ["SMTP_PORT"])

# No login: the server must refuse to take mail.
with smtplib.SMTP("127.0.0.1", port, timeout=10) as anon:
    try:
        anon.sendmail("probe@lab.invalid", ["probe@lab.invalid"], "Subject: probe\r\n\r\nx")
    except smtplib.SMTPException:
        pass
    else:
        raise SystemExit("Mailpit accepted mail without a login")

# The stored login must authenticate in plain text.
with smtplib.SMTP("127.0.0.1", port, timeout=10) as auth:
    auth.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
