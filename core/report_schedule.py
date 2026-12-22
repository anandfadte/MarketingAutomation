"""Scheduled client report emails: report windows, due-date rules, static email HTML, and delivery."""

from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, func, select

from connectors.email_sender import send_html_email
from core.agency_config import get_config_value
from core.audit_log import log_event
from core.reports import build_customer_weekly_report, create_report_share_token
from db.database import get_db
from db.models import Customer, CustomerMetricsSnapshot, ProposalRecord

log = logging.getLogger(__name__)

SCHEDULES = ("weekly", "monthly")
_DAY_WINDOWS = {"7d": 7, "14d": 14, "30d": 30, "90d": 90}
PERIOD_CHOICES = (*_DAY_WINDOWS, "last_month")

_KPIS = (
    ("SEO Authority", "seo_authority", "", True),
    ("Avg Rating", "reputation_avg", " ★", True),
    ("Organic Keywords", "organic_keywords", "", True),
    ("Organic Traffic", "organic_traffic", "/mo", True),
    ("Reviews", "review_count", "", True),
)


def report_window(period: str, today: date | None = None) -> tuple[str, str]:
    """Return (start_iso, end_iso) for a named period. Day windows end today; weekly/monthly end yesterday/last month."""
    today = today or datetime.now(timezone.utc).date()
    if period in _DAY_WINDOWS:
        return (today - timedelta(days=_DAY_WINDOWS[period] - 1)).isoformat(), today.isoformat()
    if period == "prev_week":
        end = today - timedelta(days=1)
        return (end - timedelta(days=6)).isoformat(), end.isoformat()
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1).isoformat(), end.isoformat()
    raise ValueError(f"Unknown report period '{period}'.")


def is_due(kind: str, today: date, last_sent: datetime | None) -> bool:
    """Weekly reports go out on Mondays, monthly on the 1st; a missed run is caught up on any later day."""
    days_since = (today - last_sent.date()).days if last_sent else None
    if days_since == 0:
        return False
    if kind == "weekly":
        if days_since is not None and days_since < 6:
            return False
        return today.weekday() == 0 or (days_since is not None and days_since >= 8)
    if kind == "monthly":
        if days_since is not None and days_since < 25:
            return False
        return today.day == 1 or (days_since is not None and days_since >= 32)
    return False


def _fmt(value: float | int | None, unit: str) -> str:
    if value is None:
        return "—"
    text = f"{value:,.1f}" if isinstance(value, float) and not float(value).is_integer() else f"{int(value):,}"
    return f"{text}{unit}"


def _kpi_tiles(customer_id: int, start: str, end: str) -> list[dict[str, Any]]:
    """Latest KPI values at period end, with change versus the last snapshot before the period began."""
    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)
    with get_db() as db:
        latest = db.scalars(
            select(CustomerMetricsSnapshot)
            .where(CustomerMetricsSnapshot.customer_id == customer_id, CustomerMetricsSnapshot.snapshot_date <= end_d)
            .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
        ).first()
        baseline = db.scalars(
            select(CustomerMetricsSnapshot)
            .where(CustomerMetricsSnapshot.customer_id == customer_id, CustomerMetricsSnapshot.snapshot_date < start_d)
            .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
        ).first()

    tiles = []
    for label, attr, unit, _ in _KPIS:
        now_v = getattr(latest, attr, None) if latest else None
        before_v = getattr(baseline, attr, None) if baseline else None
        delta = None
        if now_v is not None and before_v is not None and now_v != before_v:
            delta = now_v - before_v
        tiles.append({"label": label, "value": _fmt(now_v, unit), "delta": delta, "unit": unit})
    return tiles


def _links(customer: dict[str, Any], start: str, end: str) -> dict[str, str]:
    base = (get_config_value("app_base_url") or "").rstrip("/")
    if not base:
        return {}
    token = create_report_share_token(customer_id=customer["id"], start_date=start, end_date=end, ttl_days=14)
    links = {"report": f"{base}/reports/shared?token={token}"}
    if customer["portal_enabled"]:
        links["portal"] = f"{base}/portal/login"
    return links


def build_report_email(customer_id: int, kind: str, today: date | None = None) -> dict[str, Any]:
    """Compose subject, HTML and plain-text bodies for one customer's scheduled report."""
    start, end = report_window("prev_week" if kind == "weekly" else "last_month", today)
    report = build_customer_weekly_report(customer_id=customer_id, start_date=start, end_date=end)
    with get_db() as db:
        c = db.get(Customer, customer_id)
        customer = {
            "id": c.id,
            "name": c.name,
            "contact_name": c.contact_name or "",
            "portal_enabled": bool(c.portal_enabled and c.portal_username),
            "can_approve": bool(c.portal_can_approve and c.portal_enabled),
        }
        pending = db.scalar(
            select(func.count()).select_from(ProposalRecord).where(
                ProposalRecord.customer_id == customer_id, ProposalRecord.status == "pending"
            )
        ) or 0

    agency = get_config_value("agency_name") or "Your marketing team"
    label = "Weekly" if kind == "weekly" else "Monthly"
    tiles = _kpi_tiles(customer_id, start, end)
    links = _links(customer, start, end)
    summary = report["summary"]
    proposals = report["sections"]["all_proposals"][:5]

    stats = [
        ("Agent runs", summary["runs_count"]),
        ("Proposals", summary["proposals_count"]),
        ("Approved / executed", summary["approved_or_executed_count"]),
        ("Rejected", summary["rejected_count"]),
    ]
    subject = f"{label} marketing report — {customer['name']} ({start} to {end})"

    esc = html.escape
    tile_cells = []
    for t in tiles:
        delta_html = ""
        if t["delta"] is not None:
            up = t["delta"] > 0
            color = "#16a34a" if up else "#dc2626"
            delta_html = (
                f'<div style="font-size:12px;font-weight:600;color:{color};margin-top:2px;">'
                f'{"▲" if up else "▼"} {_fmt(abs(t["delta"]), "")}</div>'
            )
        tile_cells.append(
            '<td style="width:33%;padding:6px;vertical-align:top;">'
            '<div style="background:#f4f7fb;border-radius:10px;padding:12px 14px;">'
            f'<div style="font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:#64748b;">{esc(t["label"])}</div>'
            f'<div style="font-size:22px;font-weight:800;color:#0f172a;">{esc(t["value"])}</div>{delta_html}'
            "</div></td>"
        )
    while len(tile_cells) % 3:
        tile_cells.append('<td style="width:33%;"></td>')
    tile_rows = "".join(f"<tr>{''.join(tile_cells[i:i + 3])}</tr>" for i in range(0, len(tile_cells), 3))

    stat_items = "".join(
        f'<li style="margin-bottom:4px;"><strong>{esc(name)}:</strong> {value if value is not None else "none this period"}</li>'
        for name, value in stats
    )
    proposal_items = "".join(
        f'<li style="margin-bottom:4px;">{esc(p["title"])} '
        f'<span style="color:#64748b;">— {esc(p["status"].replace("_", " "))}</span></li>'
        for p in proposals
    )
    proposals_block = (
        f'<h3 style="font-size:15px;margin:22px 0 8px;color:#0f172a;">Recent proposals</h3>'
        f'<ul style="margin:0 0 8px 18px;padding:0;color:#334155;">{proposal_items}</ul>'
        if proposals
        else ""
    )
    pending_block = ""
    if pending and customer["can_approve"] and "portal" in links:
        pending_block = (
            '<div style="background:#fef9c3;border-radius:10px;padding:12px 16px;margin:18px 0;color:#854d0e;font-size:14px;">'
            f"<strong>{pending} proposal{'s' if pending != 1 else ''} awaiting your approval.</strong> "
            f'<a href="{esc(links["portal"])}" style="color:#854d0e;">Review in your portal</a></div>'
        )

    buttons = ""
    if "report" in links:
        buttons += (
            f'<a href="{esc(links["report"])}" style="display:inline-block;background:#2563eb;color:#fff;'
            'text-decoration:none;font-weight:600;padding:11px 20px;border-radius:8px;margin-right:8px;">View full report</a>'
        )
    if "portal" in links:
        buttons += (
            f'<a href="{esc(links["portal"])}" style="display:inline-block;background:#e2e8f0;color:#0f172a;'
            'text-decoration:none;font-weight:600;padding:11px 20px;border-radius:8px;">Open client portal</a>'
        )
    buttons_block = f'<div style="margin:24px 0 4px;">{buttons}</div>' if buttons else ""

    greeting = f"Hi {esc(customer['contact_name'])}," if customer["contact_name"] else "Hello,"
    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;color:#0f172a;font-size:15px;line-height:1.55;">
<div style="max-width:620px;margin:28px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 2px 14px rgba(0,0,0,.08);">
  <div style="background:linear-gradient(135deg,#0f172a,#1e3a5f);padding:26px 32px;">
    <div style="font-size:12px;color:#93c5fd;letter-spacing:.06em;text-transform:uppercase;">{esc(label)} marketing report</div>
    <div style="font-size:21px;font-weight:700;color:#fff;margin-top:4px;">{esc(customer["name"])}</div>
    <div style="font-size:13px;color:#94a3b8;margin-top:2px;">{esc(start)} to {esc(end)}</div>
  </div>
  <div style="padding:26px 32px;">
    <p style="margin:0 0 16px;">{greeting}</p>
    <p style="margin:0 0 14px;color:#334155;">Here is your {esc(label.lower())} snapshot. Arrows show change since the previous period.</p>
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:0 -6px;">{tile_rows}</table>
    <h3 style="font-size:15px;margin:22px 0 8px;color:#0f172a;">Activity this period</h3>
    <ul style="margin:0 0 8px 18px;padding:0;color:#334155;">{stat_items}</ul>
    {proposals_block}
    {pending_block}
    {buttons_block}
  </div>
  <div style="background:#f4f7fb;padding:18px 32px;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;text-align:center;">
    Prepared by {esc(agency)}. Questions? Reply to this email.
  </div>
</div></body></html>"""

    text_lines = [f"{label} marketing report — {customer['name']}", f"{start} to {end}", ""]
    for t in tiles:
        text_lines.append(f"{t['label']}: {t['value']}")
    text_lines.append("")
    text_lines += [f"{name}: {value if value is not None else 'none this period'}" for name, value in stats]
    if pending and customer["can_approve"]:
        text_lines += ["", f"{pending} proposal(s) awaiting your approval."]
    for key, text_label in (("report", "Full report"), ("portal", "Client portal")):
        if key in links:
            text_lines.append(f"{text_label}: {links[key]}")
    text_lines += ["", f"Prepared by {agency}."]

    return {
        "subject": subject,
        "html": html_body,
        "text": "\n".join(text_lines),
        "period": {"start": start, "end": end},
        "links_included": sorted(links),
    }


def send_client_report(
    customer_id: int, kind: str, *, to_email: str | None = None, mark_sent: bool = True, today: date | None = None
) -> dict[str, Any]:
    """Build and email one customer's report. Marks the schedule as sent only on success when mark_sent."""
    if kind not in SCHEDULES:
        raise ValueError(f"kind must be one of {SCHEDULES}.")
    with get_db() as db:
        c = db.get(Customer, customer_id)
        if c is None:
            raise KeyError(f"Customer {customer_id} not found.")
        recipient = (to_email or c.contact_email or "").strip()
        name, contact_name = c.name, c.contact_name or ""
    if not recipient:
        return {"ok": False, "customer_id": customer_id, "error": "No contact_email set for this customer."}

    email = build_report_email(customer_id, kind, today)
    result = send_html_email(recipient, email["subject"], email["html"], email["text"], to_name=contact_name)
    out = {
        "ok": result["ok"],
        "customer_id": customer_id,
        "to": recipient,
        "subject": email["subject"],
        "period": email["period"],
        "links_included": email["links_included"],
        "error": result["error"],
    }
    if not result["ok"]:
        log.warning("Report email failed for customer %s: %s", customer_id, result["error"])
        return out

    if mark_sent:
        with get_db() as db:
            c = db.get(Customer, customer_id)
            c.last_report_sent_at = datetime.now(timezone.utc)
    try:
        log_event(
            event_type="client_report_emailed",
            customer_id=customer_id,
            client_id=f"customer-{customer_id}",
            agent_name="system",
            actor="scheduler" if mark_sent else "agency_admin",
            summary=f"[{name}] {kind.title()} report emailed to {recipient} ({email['period']['start']} to {email['period']['end']}).",
            details={"kind": kind, "to": recipient, "links_included": email["links_included"]},
        )
    except Exception:
        log.exception("Could not write audit log for report email (customer %s).", customer_id)
    return out


def run_scheduled_reports(today: date | None = None) -> list[dict[str, Any]]:
    """Send every due weekly/monthly report. Called daily by the scheduler."""
    today = today or datetime.now(timezone.utc).date()
    with get_db() as db:
        rows = db.execute(
            select(Customer.id, Customer.contact_email, Customer.report_schedule, Customer.last_report_sent_at).where(
                Customer.status == "active", Customer.report_schedule.in_(SCHEDULES)
            )
        ).all()

    results: list[dict[str, Any]] = []
    for cid, contact_email, schedule, last_sent in rows:
        if not is_due(schedule, today, last_sent):
            continue
        if not contact_email:
            results.append({"ok": False, "customer_id": cid, "error": "No contact_email set for this customer."})
            continue
        try:
            results.append(send_client_report(cid, schedule, today=today))
        except Exception as exc:
            log.exception("Scheduled report failed for customer %s", cid)
            results.append({"ok": False, "customer_id": cid, "error": str(exc)})
    log.info("Scheduled client reports: %d due, %d sent", len(results), sum(1 for r in results if r["ok"]))
    return results
