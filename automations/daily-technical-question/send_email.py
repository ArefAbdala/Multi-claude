"""Send one email over SMTP, no browser or connector login needed.

Usage: python send_email.py --subject "Subject" < body.txt

Reads smtp.json (host, port, user, password; git-ignored) and recipient.txt
(git-ignored) from this folder. For Gmail, use an app password.
"""
import argparse
import json
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", required=True)
    args = ap.parse_args()
    try:
        cfg = json.loads((HERE / "smtp.json").read_text(encoding="utf-8"))
        to = (HERE / "recipient.txt").read_text(encoding="utf-8").strip()
    except FileNotFoundError as e:
        print(f"MISSING FILE: {e.filename} (see smtp.example.json)", file=sys.stderr)
        return 2
    body = sys.stdin.read()
    if not body.strip():
        print("Empty body", file=sys.stderr)
        return 2
    msg = EmailMessage()
    msg["Subject"] = args.subject
    msg["From"] = cfg["user"]
    msg["To"] = to
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL(cfg.get("host", "smtp.gmail.com"), int(cfg.get("port", 465)),
                              context=ssl.create_default_context(), timeout=60) as s:
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        print(f"SEND FAILED: {e}", file=sys.stderr)
        return 1
    print("SENT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
