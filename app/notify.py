"""Send a one-time password-reset code by WhatsApp (WATI) and/or email (SMTP).

Settings (Vercel → bsg-hub → Environment Variables), the same names the other group apps use:
    WATI_BASE_URL, WATI_TOKEN, WATI_OTP_TEMPLATE (default otp_password2)      -> WhatsApp
    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASS, SMTP_FROM, SMTP_FROM_NAME -> email
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.request
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders


def _env(name: str, default: str = "") -> str:
    """Settings pasted into Vercel sometimes carry quotes or spaces: drop them."""
    return os.getenv(name, default).strip().strip('"').strip("'").strip()


def wati_base() -> str:
    base = _env("WATI_BASE_URL").rstrip("/")
    for tail in ("/api/v1/sendTemplateMessage", "/api/v1", "/api/v2"):
        if base.endswith(tail):
            base = base[: -len(tail)]
    return base


def whatsapp_ready() -> bool:
    return bool(wati_base() and _env("WATI_TOKEN"))


def email_ready() -> bool:
    return bool(os.getenv("SMTP_HOST", "").strip())


def wa_number(raw: str | None) -> str | None:
    """WATI wants digits with country code: 98… -> 9198…"""
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) == 10:
        d = "91" + d
    return d if len(d) >= 11 else None


def mask_phone(raw: str | None) -> str:
    d = wa_number(raw) or ""
    return f"+{d[:2]} ••••• {d[-4:]}" if d else ""


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:2] + "•" * max(1, len(name) - 2) + "@" + domain) if domain else email


def send_whatsapp_code(phone: str, code: str) -> tuple[bool, str]:
    to = wa_number(phone)
    if not (whatsapp_ready() and to):
        return False, "WhatsApp not set up or no mobile number"
    base = wati_base()
    token = _env("WATI_TOKEN")
    body = json.dumps({
        "template_name": _env("WATI_OTP_TEMPLATE") or "otp_password2",
        "broadcast_name": "HUB_password_reset",
        "parameters": [{"name": "1", "value": code}],
    }).encode()
    req = urllib.request.Request(
        f"{base}/api/v1/sendTemplateMessage?whatsappNumber={to}", data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 # WATI sits behind a firewall that turns away Python's default "Python-urllib" agent.
                 "User-Agent": "Mozilla/5.0 (compatible; BSG-Hub/1.0)",
                 "Authorization": token if token.lower().startswith("bearer") else f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            text = res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200] if exc.fp else ""
        hint = {401: "WATI_TOKEN is wrong or expired", 403: "WATI refused the request (token or firewall)",
                404: "WATI_BASE_URL is wrong"}.get(exc.code, "")
        return False, f"WATI HTTP {exc.code}{' – ' + hint if hint else ''} {detail}".strip()
    except Exception as exc:  # noqa: BLE001
        return False, f"WATI error: {type(exc).__name__}: {exc}"
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
    # Same rule as the other group apps: accepted unless WATI explicitly declines.
    if data.get("result") in (False, "false") or data.get("validWhatsAppNumber") is False:
        return False, str(data.get("info") or data.get("message") or text[:200])
    return True, "sent"


def _addr_list(v) -> list:
    """Normalise a string / comma-list / list of emails into a clean list."""
    if not v:
        return []
    items = v if isinstance(v, (list, tuple)) else re.split(r"[;,]", str(v))
    out = []
    for x in items:
        x = (x or "").strip()
        if x and x not in out:
            out.append(x)
    return out


def send_email_html(to: str, subject: str, html: str, text_fallback: str = "",
                    cc=None, attachments=None) -> tuple[bool, str]:
    """Send a general HTML email over SMTP, optionally with CC recipients and file
    attachments (a list of (filename, bytes, mime) tuples). Returns (ok, detail)."""
    if not email_ready():
        return False, "Email not set up"
    sender = os.getenv("SMTP_FROM", "info@bharatsteels.in")
    to_list = _addr_list(to)
    cc_list = [c for c in _addr_list(cc) if c not in to_list]
    if not to_list:
        return False, "No To address"
    body = MIMEMultipart("alternative")
    if text_fallback:
        body.attach(MIMEText(text_fallback, "plain"))
    body.attach(MIMEText(html, "html"))
    if attachments:
        msg = MIMEMultipart("mixed")
        msg.attach(body)
        for fn, data, mime in attachments:
            maintype, _, subtype = (mime or "application/octet-stream").partition("/")
            part = MIMEBase(maintype or "application", subtype or "octet-stream")
            part.set_payload(data)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=fn)
            msg.attach(part)
    else:
        msg = body
    msg["Subject"] = subject
    msg["From"] = f"{os.getenv('SMTP_FROM_NAME', 'Bharat Steel Group')} <{sender}>"
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    try:
        with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=20) as s:
            s.starttls()
            if os.getenv("SMTP_USER"):
                s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS", ""))
            s.sendmail(sender, to_list + cc_list, msg.as_string())
    except Exception as exc:  # noqa: BLE001
        return False, f"SMTP error: {type(exc).__name__}: {str(exc)[:150]}"
    return True, "sent"


def mail_ready() -> bool:
    """Any outgoing-mail route available: Microsoft Graph (the OneDrive app) or SMTP."""
    try:
        from . import graph
        if graph.mail_ready():
            return True
    except Exception:  # noqa: BLE001
        pass
    return email_ready()


async def send_html_async(to: str, subject: str, html: str, text_fallback: str = "",
                          cc=None, attachments=None) -> tuple[bool, str]:
    """Send an HTML email, preferring Microsoft Graph (reuses the OneDrive app — no SMTP
    secret needed) and falling back to SMTP when configured. Returns (ok, detail)."""
    graph = None
    try:
        from . import graph as _g
        graph = _g
    except Exception:  # noqa: BLE001
        graph = None
    if graph and graph.mail_ready():
        ok, detail = await graph.send_mail(to, subject, html, cc=cc, attachments=attachments)
        if ok or not email_ready():
            return ok, detail
    # SMTP fallback (also the path when Graph isn't configured)
    if not email_ready():
        return False, "Email not set up"
    return send_email_html(to, subject, html, text_fallback, cc=cc, attachments=attachments)


def send_email_image(to: str, subject: str, png_bytes: bytes, intro_html: str = "") -> tuple[bool, str]:
    """Send an email whose body is a PNG image shown inline (and attached). Returns (ok, detail)."""
    if not email_ready():
        return False, "Email not set up"
    from email.mime.image import MIMEImage
    sender = os.getenv("SMTP_FROM", "info@bharatsteels.in")
    root = MIMEMultipart("related")
    root["Subject"] = subject
    root["From"] = f"{os.getenv('SMTP_FROM_NAME', 'Bharat Steel Group')} <{sender}>"
    root["To"] = to
    html = (f"<div style='font-family:Arial,sans-serif;color:#1e1d1d'>{intro_html}"
            "<img src='cid:report' style='max-width:100%;border:1px solid #d9e1ec'/></div>")
    root.attach(MIMEText(html, "html"))
    img = MIMEImage(png_bytes, _subtype="png")
    img.add_header("Content-ID", "<report>")
    img.add_header("Content-Disposition", "inline", filename="weekly-incomplete-report.png")
    root.attach(img)
    try:
        with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=25) as s:
            s.starttls()
            if os.getenv("SMTP_USER"):
                s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS", ""))
            s.sendmail(sender, [to], root.as_string())
    except Exception as exc:  # noqa: BLE001
        return False, f"SMTP error: {type(exc).__name__}: {str(exc)[:150]}"
    return True, "sent"


def send_email_code(to: str, name: str, code: str) -> tuple[bool, str]:
    if not email_ready():
        return False, "Email not set up"
    sender = os.getenv("SMTP_FROM", "info@bharatsteels.in")
    msg = MIMEText(
        f"Hello {name.split(' ')[0]},\n\nYour Bharat Steel Group password reset code is: {code}\n\n"
        "It works for 10 minutes. If you did not ask for this, ignore this email.\n\n— Bharat Steel Group")
    msg["Subject"] = f"Your password reset code: {code}"
    msg["From"] = f"{os.getenv('SMTP_FROM_NAME', 'Bharat Steel Group')} <{sender}>"
    msg["To"] = to
    try:
        with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=15) as s:
            s.starttls()
            if os.getenv("SMTP_USER"):
                s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS", ""))
            s.sendmail(sender, [to], msg.as_string())
    except Exception as exc:  # noqa: BLE001
        return False, f"SMTP error: {type(exc).__name__}: {str(exc)[:150]}"
    return True, "sent"
