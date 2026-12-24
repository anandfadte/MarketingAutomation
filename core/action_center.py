"""Agency action center (F140): everything across all clients that needs a person, most urgent first."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, select

from core.alerts import _health_score
from core.brand import block_message, check_draft
from db.database import get_db
from db.models import (
    Customer,
    CustomerMetricsSnapshot,
    ProposalRecord,
    ReviewReplyProposal,
    RunHistoryRecord,
)

SEVERITY = {"high": 0, "medium": 1, "low": 2}
STALE_APPROVAL_HOURS = 48
QUIET_DAYS = 14


def _age_hours(value: datetime | None) -> int:
    if value is None:
        return 0
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - value).total_seconds() // 3600))


def build_action_queue() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)

    with get_db() as db:
        customers = {c.id: c for c in db.scalars(select(Customer)).all()}

        def add(kind: str, severity: str, cid: int, title: str, detail: str, *, age: int = 0,
                link: str = "", proposal_id: str | None = None, demo: bool = False, can_bulk: bool = False) -> None:
            cust = customers.get(cid)
            if cust is None:
                return
            items.append({
                "kind": kind, "severity": "low" if demo else severity, "customer_id": cid,
                "customer_name": cust.name, "title": title, "detail": detail, "age_hours": age,
                "link": link or f"/?customer_id={cid}", "proposal_id": proposal_id, "demo": demo, "can_bulk": can_bulk,
            })

        pending = db.scalars(select(ProposalRecord).where(ProposalRecord.status == "pending")).all()
        for p in pending:
            cust = customers.get(p.customer_id)
            if cust is None:
                continue
            age = _age_hours(p.created_at)
            guard = check_draft(p.customer_id, p.after_state)
            if cust.status == "paused":
                add("approval", "low", p.customer_id, p.title, "Waiting; the client is paused.", age=age,
                    proposal_id=p.proposal_id, demo=p.mock)
            elif guard["status"] == "blocked":
                add("brand", "high", p.customer_id, p.title, block_message(guard), age=age,
                    proposal_id=p.proposal_id, demo=p.mock)
            else:
                stale = age >= STALE_APPROVAL_HOURS
                detail = f"Waiting {age // 24} days for approval." if stale else "Ready for approval."
                if guard["status"] == "warn":
                    detail += " Brand check has a warning."
                add("approval", "high" if stale else "medium", p.customer_id, p.title, detail, age=age,
                    proposal_id=p.proposal_id, demo=p.mock, can_bulk=guard["status"] == "pass" and not p.mock)

        for r in db.scalars(select(ReviewReplyProposal).where(ReviewReplyProposal.status == "pending")).all():
            add("review", "high" if r.review_rating <= 3 else "medium", r.customer_id,
                f"Reply to a {r.review_rating}-star {r.platform} review by {r.review_author or 'a customer'}",
                (r.review_text or "")[:160], age=_age_hours(r.created_at))

        recent = now - timedelta(days=14)
        for p in db.scalars(select(ProposalRecord).where(
                ProposalRecord.status.in_(("failed", "approved_manual")), ProposalRecord.mock.is_not(True))).all():
            message = (p.execution_result or {}).get("message", "")
            if p.status == "approved_manual":
                add("manual", "medium", p.customer_id, p.title, message or "Approved. Apply it by hand, then mark it done.",
                    age=_age_hours(p.updated_at), proposal_id=p.proposal_id)
            elif _age_hours(p.updated_at) <= 14 * 24:
                add("failed", "high", p.customer_id, p.title, message or "Publishing failed.",
                    age=_age_hours(p.updated_at), proposal_id=p.proposal_id)

        for cid, cust in customers.items():
            if cust.status != "active":
                continue
            snap = db.scalars(select(CustomerMetricsSnapshot).where(CustomerMetricsSnapshot.customer_id == cid)
                              .order_by(desc(CustomerMetricsSnapshot.snapshot_date)).limit(1)).first()
            waiting = sum(1 for p in pending if p.customer_id == cid and not p.mock)
            if snap and cust.alert_health_min is not None:
                score = _health_score(snap, waiting, cust.status)
                if score < cust.alert_health_min:
                    add("threshold", "high", cid, f"Health score is {score}", f"Your threshold is {cust.alert_health_min}.")
            if snap and cust.alert_reputation_min is not None and snap.reputation_avg is not None \
                    and snap.reputation_avg < cust.alert_reputation_min:
                add("threshold", "high", cid, f"Rating is {snap.reputation_avg:.1f}",
                    f"Your threshold is {cust.alert_reputation_min:.1f}.")
            run = db.scalars(select(RunHistoryRecord).where(
                RunHistoryRecord.customer_id == cid, RunHistoryRecord.mock.is_not(True))
                .order_by(desc(RunHistoryRecord.started_at)).limit(1)).first()
            if run is None:
                add("quiet", "low", cid, "No check has been run yet", "Run the first SEO check.")
            elif _age_hours(run.started_at) >= QUIET_DAYS * 24:
                add("quiet", "low", cid, "Account has gone quiet",
                    f"Last check was {_age_hours(run.started_at) // 24} days ago.")
            if not cust.contact_email:
                add("setup", "low", cid, "No client contact email", "Reports cannot be sent without one.",
                    link=f"/settings?customer_id={cid}")

    items.sort(key=lambda i: (SEVERITY[i["severity"]], -i["age_hours"], i["customer_name"]))
    return {
        "items": items,
        "counts": {s: sum(1 for i in items if i["severity"] == s) for s in SEVERITY},
        "clients_needing_attention": len({i["customer_id"] for i in items if i["severity"] != "low"}),
        "clients_total": len(customers),
    }
