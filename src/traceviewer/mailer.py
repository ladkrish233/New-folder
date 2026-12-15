"""Plain-text email over SMTP for alert and health notifications (standard library). Works with Outlook/Microsoft 365
(``smtp.office365.com`` port 587, STARTTLS), Gmail, SES and any SMTP relay.

Configuration (server environment, never per tenant):
  OPENLOGFIRE_SMTP_HOST       required; email is off while it is empty
  OPENLOGFIRE_SMTP_PORT       default 587 (465 with security=ssl, 25 with none)
  OPENLOGFIRE_SMTP_SECURITY   starttls (default) | ssl | none
  OPENLOGFIRE_SMTP_USER / OPENLOGFIRE_SMTP_PASSWORD (or OPENLOGFIRE_SMTP_PASSWORD_FILE)
  OPENLOGFIRE_SMTP_FROM       sender address; default the user
"""

from __future__ import annotations

import os
import re
import smtplib
import ssl
from email.message import EmailMessage

ADDRESS = re.compile(r"[^@\s<>,;\"']{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}\Z")
MAX_RECIPIENTS = 10


class MailError(Exception):
    pass


def configured() -> bool:
    return bool(os.environ.get("OPENLOGFIRE_SMTP_HOST", "").strip())


def parse_addresses(text) -> list[str]:
    """Comma/space separated addresses; each must look like an address (no names, no header tricks). Raises MailError."""
    out = [a for a in re.split(r"[,;\s]+", str(text or "")) if a]
    if not out:
        raise MailError("at least one email address is required")
    if len(out) > MAX_RECIPIENTS:
        raise MailError(f"at most {MAX_RECIPIENTS} addresses")
    for a in out:
        if not ADDRESS.match(a):
            raise MailError(f"{a[:60]!r} is not a valid email address")
    return out


def _password() -> str:
    pw = os.environ.get("OPENLOGFIRE_SMTP_PASSWORD", "")
    path = os.environ.get("OPENLOGFIRE_SMTP_PASSWORD_FILE", "")
    if not pw and path:
        try:
            with open(path, encoding="utf-8") as f:
                pw = f.read().strip()
        except OSError:
            raise MailError("the SMTP password file cannot be read") from None
    return pw


def send(to: list[str], subject: str, body: str) -> None:
    """Send one message. Raises MailError with a short reason (never the password)."""
    if not configured():
        raise MailError("email is not configured: set OPENLOGFIRE_SMTP_HOST")
    host = os.environ["OPENLOGFIRE_SMTP_HOST"].strip()
    security = os.environ.get("OPENLOGFIRE_SMTP_SECURITY", "starttls").strip().lower()
    if security not in ("starttls", "ssl", "none"):
        raise MailError("OPENLOGFIRE_SMTP_SECURITY must be starttls, ssl or none")
    port = int(os.environ.get("OPENLOGFIRE_SMTP_PORT") or {"ssl": 465, "none": 25}.get(security, 587))
    user = os.environ.get("OPENLOGFIRE_SMTP_USER", "")
    sender = os.environ.get("OPENLOGFIRE_SMTP_FROM") or user
    if not sender:
        raise MailError("set OPENLOGFIRE_SMTP_FROM (or OPENLOGFIRE_SMTP_USER)")
    msg = EmailMessage()
    try:
        msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(parse_addresses(",".join(to))), subject.replace("\r", " ").replace("\n", " ")[:200]
    except ValueError as e:  # a header the email package refuses
        raise MailError(f"invalid message header: {e}") from None
    msg.set_content(body)
    ctx = ssl.create_default_context()
    try:
        with (smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) if security == "ssl" else smtplib.SMTP(host, port, timeout=20)) as s:
            if security == "starttls":
                s.starttls(context=ctx)
            if user:
                s.login(user, _password())
            s.send_message(msg, to_addrs=to)
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"{type(e).__name__}: {str(e)[:150]}") from None
