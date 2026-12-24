"""White-label per-customer weekly report builder, signed share links, and optional SMTP delivery (F036)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import smtplib
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from sqlalchemy import desc, select

from core.audit_log import list_audit_logs
from core.config import get_settings
from core.customers import get_customer
from core.outcomes import get_outcome_snapshots_for_proposals
from db.database import get_db
from db.models import ProposalRecord, RunHistoryRecord


def _parse_window(start_date: str | None, end_date: str | None) -> tuple[date, date, datetime, datetime]:
    today = datetime.now(timezone.utc).date()
    end_d = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else today
    start_d = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else (end_d - timedelta(days=6))
    start_dt = datetime.combine(start_d, dt_time.min, tzinfo=timezone.utc)
    end_dt = datetime.combine(end_d, dt_time.max, tzinfo=timezone.utc)
    return start_d, end_d, start_dt, end_dt


def client_safe_digest(markdown: str) -> str:
    """Drop invented figures from a digest before a client sees it (older runs still contain them)."""
    return "\n".join(
        line for line in (markdown or "").splitlines() if "[MOCK]" not in line and "[DEMO DATA" not in line
    )


def is_smtp_configured() -> bool:
    s = get_settings()
    return bool(s.smtp_host and s.smtp_from_email)


def build_customer_weekly_report(
    *,
    customer_id: int,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Assemble a strict, non-fabricated white-label report for one customer and date range."""
    customer = get_customer(customer_id)
    if customer is None:
        raise KeyError(f"Customer {customer_id} not found.")

    start_d, end_d, start_dt, end_dt = _parse_window(start_date, end_date)
    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()

    with get_db() as db:
        # Demo runs and proposals are for the agency's eyes only; remember them so their history is hidden too.
        demo_threads = set(db.scalars(
            select(RunHistoryRecord.thread_id).where(
                RunHistoryRecord.customer_id == customer_id, RunHistoryRecord.mock.is_(True)
            )
        ).all())
        demo_proposals = set(db.scalars(
            select(ProposalRecord.proposal_id).where(
                ProposalRecord.customer_id == customer_id, ProposalRecord.mock.is_(True)
            )
        ).all())

        runs = db.scalars(
            select(RunHistoryRecord)
            .where(
                RunHistoryRecord.customer_id == customer_id,
                RunHistoryRecord.mock.is_not(True),
                RunHistoryRecord.started_at >= start_dt,
                RunHistoryRecord.started_at <= end_dt,
            )
            .order_by(desc(RunHistoryRecord.started_at))
        ).all()

        proposals = db.scalars(
            select(ProposalRecord)
            .where(
                ProposalRecord.customer_id == customer_id,
                ProposalRecord.mock.is_not(True),
                ProposalRecord.created_at >= start_dt,
                ProposalRecord.created_at <= end_dt,
            )
            .order_by(desc(ProposalRecord.created_at))
        ).all()

        # Also include any executed onpage_update proposals that received +7d/+14d outcomes during this window
        all_onpage_props = db.scalars(
            select(ProposalRecord)
            .where(
                ProposalRecord.customer_id == customer_id,
                ProposalRecord.mock.is_not(True),
                ProposalRecord.action_type == "onpage_update",
                ProposalRecord.status.in_(["executed", "approved_manual"]),
            )
            .order_by(desc(ProposalRecord.updated_at))
        ).all()

    raw_audit_rows = list_audit_logs(
        customer_id=customer_id,
        start_date=start_iso,
        end_date=end_iso,
        limit=250,
    )
    # Exclude internal agency-admin setup events from client-facing weekly reports
    audit_rows = [
        r for r in raw_audit_rows
        if r.get("event_type") not in {"customer_onboarded", "customer_settings_updated", "kill_switch_updated"}
        and not r.get("mock")
        and r.get("thread_id") not in demo_threads
        and r.get("proposal_id") not in demo_proposals
    ]

    # Categorize insights from actual runs in this window
    technical_issues: list[dict[str, Any]] = []
    ranking_movements: list[dict[str, Any]] = []
    content_decay: list[dict[str, Any]] = []
    internal_links: list[dict[str, Any]] = []
    geo_notes: list[dict[str, Any]] = []
    run_summaries: list[dict[str, Any]] = []

    for r in runs:
        run_summaries.append(
            {
                "id": r.id,
                "agent_name": r.agent_name,
                "task_type": r.task_type,
                "status": r.status,
                "mock": bool(r.mock),
                "proposal_count": r.proposal_count,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "digest_markdown": client_safe_digest(r.digest_markdown),
            }
        )
        for ins in r.insights or []:
            if ins.get("mock"):
                continue
            itype = ins.get("type", "")
            if itype == "technical_health":
                technical_issues.append(ins)
            elif itype == "ranking_movement":
                ranking_movements.append(ins)
            elif itype == "content_decay":
                content_decay.append(ins)
            elif itype == "internal_linking":
                internal_links.append(ins)
            elif itype in {"geo_readiness", "geo_visibility_placeholder"}:
                geo_notes.append(ins)

    # Outcome tracking (F031) for executed onpage_update proposals
    onpage_ids = [p.proposal_id for p in all_onpage_props]
    outcomes_map = get_outcome_snapshots_for_proposals(onpage_ids)
    measured_outcomes: list[dict[str, Any]] = []
    for p in all_onpage_props:
        snaps = outcomes_map.get(p.proposal_id, {})
        if not snaps:
            continue
        before = snaps.get("before")
        d7 = snaps.get("7d")
        d14 = snaps.get("14d")
        latest = d14 or d7
        ctr_delta = None
        pos_delta = None
        if before and latest:
            ctr_delta = round(float(latest.get("ctr", 0)) - float(before.get("ctr", 0)), 4)
            pos_delta = round(float(latest.get("position", 0)) - float(before.get("position", 0)), 2)
        measured_outcomes.append(
            {
                "proposal_id": p.proposal_id,
                "title": p.title,
                "url": (p.payload or {}).get("url") or (p.before_state or {}).get("url") or "",
                "status": p.status,
                "before": before,
                "day_7": d7,
                "day_14": d14,
                "ctr_delta": ctr_delta,
                "position_delta": pos_delta,
            }
        )

    # Proposal breakdown (real counts only when proposals exist)
    proposal_items = [
        {
            "proposal_id": p.proposal_id,
            "channel": p.channel,
            "action_type": p.action_type,
            "title": p.title,
            "status": p.status,
            "decided_by": p.decided_by,
            "decision_notes": p.decision_notes,
            "mock": bool(p.mock),
            "before_state": p.before_state or {},
            "after_state": p.after_state or {},
            "execution_message": (p.execution_result or {}).get("message") if p.execution_result else None,
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in proposals
    ]

    reputation_actions = [p for p in proposal_items if p["channel"] == "reputation" or p["action_type"] == "review_reply"]
    onpage_actions = [p for p in proposal_items if p["action_type"] == "onpage_update"]

    return {
        "customer": {
            "id": customer["id"],
            "name": customer["name"],
            "website_url": customer.get("website_url") or "",
            "industry": customer.get("industry") or "",
            "status": customer.get("status") or "active",
        },
        "period": {
            "start_date": start_iso,
            "end_date": end_iso,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "email_configured": is_smtp_configured(),
        "has_any_data": bool(runs or proposals or measured_outcomes),
        "summary": {
            "runs_count": len(runs) if runs else None,
            "proposals_count": len(proposals) if proposals else None,
            "approved_or_executed_count": (
                sum(1 for p in proposals if p.status in {"approved", "executed", "approved_manual"})
                if proposals
                else None
            ),
            "rejected_count": (sum(1 for p in proposals if p.status == "rejected") if proposals else None),
            "outcomes_tracked_count": len(measured_outcomes) if measured_outcomes else None,
            "audit_events_count": len(audit_rows) if audit_rows else None,
        },
        "sections": {
            "runs": run_summaries,
            "technical_health": technical_issues,
            "ranking_movements": ranking_movements,
            "content_decay": content_decay,
            "internal_links": internal_links,
            "geo_visibility": geo_notes,
            "onpage_proposals": onpage_actions,
            "reputation_actions": reputation_actions,
            "all_proposals": proposal_items,
            "outcomes": measured_outcomes,
            "audit_log": audit_rows,
        },
    }


def _share_signing_key() -> bytes:
    settings = get_settings()
    key = (settings.auth_secret_key or settings.credentials_encryption_key or "local-report-share-key").strip()
    return key.encode("utf-8")


def create_report_share_token(
    *,
    customer_id: int,
    start_date: str,
    end_date: str,
    ttl_days: int = 7,
) -> str:
    """Create an HMAC-signed token granting read-only access to one customer report."""
    now = int(time.time())
    payload = {
        "cid": int(customer_id),
        "sd": start_date,
        "ed": end_date,
        "exp": now + max(1, ttl_days) * 86400,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_share_signing_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_report_share_token(token: str | None) -> dict[str, Any] | None:
    """Verify a shareable report token and return its {cid, sd, ed, exp} payload."""
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected = hmac.new(_share_signing_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def send_report_email(*, to_email: str, customer_name: str, subject: str, html_body: str) -> dict[str, Any]:
    """Send a white-label weekly report email via configured SMTP settings."""
    if not is_smtp_configured():
        return {"sent": False, "reason": "SMTP credentials are not configured in .env."}

    s = get_settings()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = s.smtp_from_email
    msg["To"] = to_email
    msg.set_content(f"Weekly Marketing Report for {customer_name}. Please view in an HTML-capable email client.")
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as server:
        server.starttls()
        if s.smtp_user and s.smtp_password:
            server.login(s.smtp_user, s.smtp_password)
        server.send_message(msg)

    return {"sent": True, "to": to_email, "subject": subject}
