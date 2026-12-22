"""SMTP email delivery using agency-wide config from AgencyConfig DB."""
from __future__ import annotations

import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from core.agency_config import get_config_value


def _get_smtp_settings() -> dict:
    return {
        "host": get_config_value("smtp_host") or "",
        "port": int(get_config_value("smtp_port") or 587),
        "user": get_config_value("smtp_user") or "",
        "password": get_config_value("smtp_password") or "",
        "from_email": get_config_value("smtp_from_email") or "",
        "from_name": get_config_value("agency_name") or "Marketing Automation",
    }


def send_digest_email(
    to_email: str,
    to_name: str,
    customer_name: str,
    digest_markdown: str,
    subject: str | None = None,
) -> dict:
    """Send the weekly digest to a client contact. Returns {ok, error}."""
    cfg = _get_smtp_settings()
    if not cfg["host"] or not cfg["from_email"]:
        return {"ok": False, "error": "SMTP not configured. Set smtp_host and smtp_from_email in Admin → Email."}

    subject = subject or f"Weekly Marketing Report — {customer_name}"
    html_body = _markdown_to_html(digest_markdown, customer_name, to_name)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{cfg['from_name']} <{cfg['from_email']}>"
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    msg.attach(MIMEText(_plain_text(digest_markdown), "plain"))
    msg.attach(MIMEText(html_body, "html"))

    return _deliver(cfg, msg, to_email)


def send_html_email(
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    to_name: str = "",
) -> dict:
    """Send a prebuilt HTML email (with plain-text fallback) via the agency SMTP config. Returns {ok, error}."""
    cfg = _get_smtp_settings()
    if not cfg["host"] or not cfg["from_email"]:
        return {"ok": False, "error": "SMTP not configured. Set smtp_host and smtp_from_email in Admin → Email."}

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{cfg['from_name']} <{cfg['from_email']}>"
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return _deliver(cfg, msg, to_email)


def _deliver(cfg: dict, msg: MIMEMultipart, to_email: str) -> dict:
    try:
        context = ssl.create_default_context()
        if cfg["port"] == 465:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=context, timeout=20) as server:
                if cfg["user"] and cfg["password"]:
                    server.login(cfg["user"], cfg["password"])
                server.sendmail(cfg["from_email"], [to_email], msg.as_string())
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=20) as server:
                server.ehlo()
                server.starttls(context=context)
                if cfg["user"] and cfg["password"]:
                    server.login(cfg["user"], cfg["password"])
                server.sendmail(cfg["from_email"], [to_email], msg.as_string())
        return {"ok": True, "error": None}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _plain_text(md: str) -> str:
    """Strip basic markdown to plain text for the text/plain MIME part."""
    import re
    text = re.sub(r"#{1,6}\s+", "", md)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    text = re.sub(r"\[(.+?)\]\(.+?\)", r"\1", text)
    return text.strip()


def _markdown_to_html(md: str, customer_name: str, to_name: str) -> str:
    """Convert markdown digest to a clean branded HTML email."""
    import re

    def convert_md(text: str) -> str:
        text = re.sub(r"^### (.+)$", r"<h3>\1</h3>", text, flags=re.MULTILINE)
        text = re.sub(r"^## (.+)$", r"<h2>\1</h2>", text, flags=re.MULTILINE)
        text = re.sub(r"^# (.+)$", r"<h1>\1</h1>", text, flags=re.MULTILINE)
        text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
        text = re.sub(r"`(.+?)`", r"<code>\1</code>", text)
        text = re.sub(r"^\s*[-*]\s+(.+)$", r"<li>\1</li>", text, flags=re.MULTILINE)
        text = re.sub(r"(<li>.*?</li>(\n|$))+", lambda m: f"<ul>{m.group()}</ul>", text, flags=re.DOTALL)
        paragraphs = []
        for block in re.split(r"\n{2,}", text):
            block = block.strip()
            if not block:
                continue
            if block.startswith("<h") or block.startswith("<ul"):
                paragraphs.append(block)
            else:
                block = block.replace("\n", "<br>")
                paragraphs.append(f"<p>{block}</p>")
        return "\n".join(paragraphs)

    body_html = convert_md(md)
    greeting = f"Hi {to_name}," if to_name else "Hello,"

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  body {{ margin:0; padding:0; background:#f4f7fb; font-family:'Helvetica Neue',Helvetica,Arial,sans-serif; color:#1a2340; font-size:15px; line-height:1.6; }}
  .wrap {{ max-width:620px; margin:32px auto; background:#fff; border-radius:12px; overflow:hidden; box-shadow:0 2px 16px rgba(0,0,0,0.08); }}
  .header {{ background:linear-gradient(135deg,#0d1526,#111b30); padding:28px 32px; }}
  .header h1 {{ margin:0; font-size:20px; color:#fff; font-weight:700; letter-spacing:-0.3px; }}
  .header p {{ margin:4px 0 0; font-size:13px; color:#8fa3cc; }}
  .body {{ padding:28px 32px; }}
  .greeting {{ font-size:16px; margin-bottom:20px; color:#1a2340; }}
  h1,h2 {{ color:#111b30; font-size:17px; margin:24px 0 8px; border-bottom:1px solid #e8edf5; padding-bottom:6px; }}
  h3 {{ color:#1a2340; font-size:15px; margin:16px 0 6px; }}
  p {{ margin:0 0 14px; color:#2d3a52; }}
  ul {{ margin:0 0 14px 20px; padding:0; }}
  li {{ margin-bottom:4px; color:#2d3a52; }}
  strong {{ color:#111b30; }}
  code {{ background:#f0f4fa; border-radius:4px; padding:1px 5px; font-size:13px; color:#4b7fff; }}
  .footer {{ background:#f4f7fb; padding:20px 32px; border-top:1px solid #e8edf5; font-size:12px; color:#8fa3cc; text-align:center; }}
  .footer a {{ color:#4b7fff; text-decoration:none; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>Weekly Marketing Report</h1>
    <p>{customer_name}</p>
  </div>
  <div class="body">
    <div class="greeting">{greeting}</div>
    {body_html}
  </div>
  <div class="footer">
    This report was automatically generated by your marketing automation platform.<br>
    Questions? Reply to this email or contact your account manager.
  </div>
</div>
</body>
</html>"""
