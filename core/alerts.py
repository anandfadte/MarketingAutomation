"""KPI alert threshold checks — sends Telegram alerts when configured limits are breached."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from db.models import Customer, CustomerMetricsSnapshot, ProposalRecord

log = logging.getLogger(__name__)

_COOLDOWN_HOURS = 24


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _health_score(snap: CustomerMetricsSnapshot, pending_proposals: int, customer_status: str) -> int:
    score = 100
    if customer_status == "paused":
        score -= 25
    if snap.seo_authority is None:
        score -= 20
    elif snap.seo_authority < 20:
        score -= 10
    if snap.reputation_avg is not None and snap.reputation_avg < 4.0:
        score -= 10
    if pending_proposals > 5:
        score -= 15
    elif pending_proposals > 2:
        score -= 7
    return max(0, min(100, score))


def check_and_send_alerts(customer_id: int, db: Session) -> dict[str, Any]:
    """Check all configured alert thresholds for a customer and send Telegram alerts if breached.

    Returns a summary dict with keys: customer_id, alerts_sent, breaches.
    """
    from connectors.telegram import send_telegram_message
    from core.agency_config import get_config_value

    customer = db.get(Customer, customer_id)
    if customer is None or customer.status == "paused":
        return {"customer_id": customer_id, "alerts_sent": 0, "breaches": []}

    # --- cooldown check -------------------------------------------------------
    if customer.last_alert_sent_at:
        last = customer.last_alert_sent_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if (_now() - last) < timedelta(hours=_COOLDOWN_HOURS):
            return {"customer_id": customer_id, "alerts_sent": 0, "breaches": [], "skipped": "cooldown"}

    # --- gather current KPIs --------------------------------------------------
    snap = db.scalars(
        select(CustomerMetricsSnapshot)
        .where(CustomerMetricsSnapshot.customer_id == customer_id)
        .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
        .limit(1)
    ).first()

    prev_snap = db.scalars(
        select(CustomerMetricsSnapshot)
        .where(CustomerMetricsSnapshot.customer_id == customer_id)
        .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
        .offset(1)
        .limit(1)
    ).first()

    pending_count = db.scalar(
        select(ProposalRecord)
        .where(ProposalRecord.customer_id == customer_id, ProposalRecord.status == "pending")
        .with_only_columns(__import__("sqlalchemy").func.count())
    ) or 0

    breaches: list[str] = []

    # Health score
    if snap and customer.alert_health_min is not None:
        score = _health_score(snap, pending_count, customer.status)
        if score < customer.alert_health_min:
            breaches.append(f"🔴 Health Score: *{score}* (threshold: ≥{customer.alert_health_min})")

    # Reputation
    if snap and snap.reputation_avg is not None and customer.alert_reputation_min is not None:
        if snap.reputation_avg < customer.alert_reputation_min:
            breaches.append(
                f"🔴 Reputation: *{snap.reputation_avg:.1f}★* (threshold: ≥{customer.alert_reputation_min:.1f})"
            )

    # SEO authority drop (week-on-week)
    if (
        snap and prev_snap
        and snap.seo_authority is not None and prev_snap.seo_authority is not None
        and customer.alert_seo_drop is not None
    ):
        drop = prev_snap.seo_authority - snap.seo_authority
        if drop >= customer.alert_seo_drop:
            breaches.append(
                f"🔴 SEO Authority dropped *{drop:.1f} pts* "
                f"({prev_snap.seo_authority:.0f} → {snap.seo_authority:.0f}, threshold: -{customer.alert_seo_drop})"
            )

    # Pending proposals backlog
    if customer.alert_pending_max is not None and pending_count > customer.alert_pending_max:
        breaches.append(
            f"🟡 Pending Proposals: *{pending_count}* awaiting approval (threshold: >{customer.alert_pending_max})"
        )

    if not breaches:
        return {"customer_id": customer_id, "alerts_sent": 0, "breaches": []}

    # --- build and send Telegram message -------------------------------------
    base_url = get_config_value("app_base_url") or ""
    dashboard_link = f"{base_url}/?customer_id={customer_id}" if base_url else ""

    safe_name = re.sub(r"([_*`\[])", r"\\\1", customer.name)
    lines = [
        f"⚠️ *KPI Alert — {safe_name}*",
        "━━━━━━━━━━━━━━━━━━━━",
    ] + breaches + ["━━━━━━━━━━━━━━━━━━━━"]
    if dashboard_link:
        lines.append(f"[👉 View Dashboard]({dashboard_link})")

    message = "\n".join(lines)

    try:
        send_telegram_message(message, parse_mode="Markdown")
        customer.last_alert_sent_at = _now()
        db.flush()
        log.info("Alert sent for customer %s (%d breaches)", customer.name, len(breaches))
        return {"customer_id": customer_id, "alerts_sent": 1, "breaches": breaches}
    except Exception as exc:
        log.error("Failed to send alert for customer %s: %s", customer.name, exc)
        return {"customer_id": customer_id, "alerts_sent": 0, "breaches": breaches, "error": str(exc)}


def run_alert_check_for_all_customers(db: Session) -> dict[str, Any]:
    """Run alert checks for every active customer. Called by APScheduler."""
    from sqlalchemy import select as _select
    customers = db.scalars(_select(Customer).where(Customer.status == "active")).all()
    results = []
    for c in customers:
        try:
            result = check_and_send_alerts(c.id, db)
            results.append(result)
        except Exception as exc:
            log.error("Alert check failed for customer %s: %s", c.id, exc)
            results.append({"customer_id": c.id, "error": str(exc)})
    total_sent = sum(r.get("alerts_sent", 0) for r in results)
    log.info("Alert check complete — %d/%d customers alerted", total_sent, len(results))
    return {"checked": len(results), "alerted": total_sent, "results": results}
