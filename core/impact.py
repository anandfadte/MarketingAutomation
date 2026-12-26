"""Proof-of-value ledger (F130): what the platform did, counted from its own records."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, select

from core.agency_config import get_agency_config, set_agency_config
from db.database import get_db
from db.models import AuditLogRecord, Customer, ProposalRecord, ReviewReplyProposal, RunHistoryRecord

# Minutes a person would spend doing one of these by hand. Editable; these are starting assumptions.
DEFAULT_MINUTES = {
    "onpage_update": 30,
    "llms_txt_publish": 45,
    "review_reply": 10,
    "social_post_draft": 30,
    "nurture_email_draft": 60,
    "ads_change": 20,
    "content_page_draft": 90,
    "report": 30,
    "other": 20,
}
LABELS = {
    "onpage_update": "Page title and description updates",
    "llms_txt_publish": "AI summary files (llms.txt)",
    "review_reply": "Review replies",
    "social_post_draft": "Social posts",
    "nurture_email_draft": "Emails",
    "ads_change": "Ad account changes",
    "content_page_draft": "Pages written for buyer questions",
    "report": "Performance digests",
    "other": "Other actions",
}
ACCEPTED = {"approved", "executed", "approved_manual"}


def get_assumptions() -> dict[str, Any]:
    try:
        saved = json.loads(get_agency_config("impact_assumptions") or "{}")
    except json.JSONDecodeError:
        saved = {}
    return {
        "minutes": {**DEFAULT_MINUTES, **(saved.get("minutes") or {})},
        "hourly_rate": saved.get("hourly_rate"),
        "currency": saved.get("currency") or "Rs",
    }


def save_assumptions(minutes: dict[str, float], hourly_rate: float | None, currency: str) -> dict[str, Any]:
    clean = {k: max(0.0, float(v)) for k, v in minutes.items() if k in DEFAULT_MINUTES}
    set_agency_config("impact_assumptions", json.dumps(
        {"minutes": clean, "hourly_rate": hourly_rate, "currency": currency.strip()[:8]}))
    return get_assumptions()


def _kind(action_type: str) -> str:
    if action_type in DEFAULT_MINUTES:
        return action_type
    return "ads_change" if action_type.startswith("ads_") or "budget" in action_type or "bid" in action_type else "other"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def build_ledger(*, customer_id: int | None = None, days: int = 30) -> dict[str, Any]:
    """Demo (mock) records are never counted."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    assumptions = get_assumptions()

    with get_db() as db:
        def scoped(stmt, model, when):
            stmt = stmt.where(when >= since)
            return stmt.where(model.customer_id == customer_id) if customer_id is not None else stmt

        proposals = db.scalars(scoped(
            select(ProposalRecord).where(ProposalRecord.mock.is_not(True)).order_by(desc(ProposalRecord.updated_at)),
            ProposalRecord, ProposalRecord.updated_at)).all()
        replies = db.scalars(scoped(select(ReviewReplyProposal), ReviewReplyProposal, ReviewReplyProposal.created_at)).all()
        runs = db.scalars(scoped(
            select(RunHistoryRecord).where(RunHistoryRecord.mock.is_not(True), RunHistoryRecord.digest_markdown != ""),
            RunHistoryRecord, RunHistoryRecord.started_at)).all()
        stopped = db.scalars(scoped(
            select(AuditLogRecord).where(AuditLogRecord.event_type == "guardrail_blocked",
                                         AuditLogRecord.mock.is_not(True)),
            AuditLogRecord, AuditLogRecord.created_at)).all()
        names = {c.id: c.name for c in db.scalars(select(Customer)).all()}

        done: dict[str, int] = {}
        changes = []
        for p in proposals:
            if p.status not in ACCEPTED:
                continue
            done[_kind(p.action_type)] = done.get(_kind(p.action_type), 0) + 1
            changes.append({
                "customer_name": names.get(p.customer_id, ""), "title": p.title, "status": p.status,
                "approved_by": p.decided_by, "when": _iso(p.updated_at),
            })
        approved_replies = sum(1 for r in replies if r.status in {"approved", "posted"})
        if approved_replies:
            done["review_reply"] = done.get("review_reply", 0) + approved_replies
        if runs:
            done["report"] = len(runs)

        lines = [{"kind": k, "label": LABELS[k], "count": n, "minutes_each": assumptions["minutes"][k],
                  "hours": round(n * assumptions["minutes"][k] / 60, 1)}
                 for k, n in sorted(done.items(), key=lambda kv: -kv[1])]
        hours = round(sum(n * assumptions["minutes"][k] for k, n in done.items()) / 60, 1)
        rate = assumptions["hourly_rate"]
        return {
            "days": days,
            "customer_id": customer_id,
            "totals": {
                "drafted": len(proposals) + len(replies),
                "approved": sum(1 for p in proposals if p.status in ACCEPTED) + approved_replies,
                "published": sum(1 for p in proposals if p.status == "executed")
                             + sum(1 for r in replies if r.status == "posted"),
                "awaiting_manual": sum(1 for p in proposals if p.status == "approved_manual"),
                "rejected": sum(1 for p in proposals if p.status == "rejected")
                            + sum(1 for r in replies if r.status == "rejected"),
                "stopped_by_guardrails": len({s.proposal_id or s.id for s in stopped}),
                "digests": len(runs),
            },
            "lines": lines,
            "hours_saved_estimate": hours,
            "value_estimate": round(hours * rate) if rate else None,
            "assumptions": assumptions,
            "changes": changes[:50],
        }
