"""Audit logging helper for recording proposals, decisions, executions, and metric deltas."""

from __future__ import annotations

import logging
from datetime import datetime, time, timezone
from typing import Any

from sqlalchemy import desc, select

from db.database import get_db
from db.models import AuditLogRecord, Customer, ProposalRecord

logger = logging.getLogger(__name__)


def log_event(
    *,
    event_type: str,
    customer_id: int = 1,
    client_id: str = "default-client",
    agent_name: str,
    summary: str,
    proposal_id: str | None = None,
    thread_id: str | None = None,
    actor: str = "system",
    details: dict[str, Any] | None = None,
    before_metrics: dict[str, Any] | None = None,
    after_metrics: dict[str, Any] | None = None,
    mock: bool = False,
) -> str:
    """Persist an immutable audit log entry scoped to a customer and return its ID."""
    record = AuditLogRecord(
        customer_id=customer_id,
        event_type=event_type,
        client_id=client_id,
        agent_name=agent_name,
        proposal_id=proposal_id,
        thread_id=thread_id,
        actor=actor,
        summary=summary,
        details=details or {},
        before_metrics=before_metrics,
        after_metrics=after_metrics,
        mock=mock,
    )
    with get_db() as db:
        db.add(record)
        db.flush()
        record_id = record.id

    logger.info(
        "[AUDIT] %s | customer=%s client=%s agent=%s proposal=%s actor=%s mock=%s | %s",
        event_type,
        customer_id,
        client_id,
        agent_name,
        proposal_id,
        actor,
        mock,
        summary,
    )
    return record_id


def _parse_date_bound(date_str: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not date_str:
        return None
    raw = date_str.strip()
    if not raw:
        return None
    if len(raw) == 10:
        d = datetime.strptime(raw, "%Y-%m-%d").date()
        return datetime.combine(d, time.max if end_of_day else time.min, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def list_audit_logs(
    *,
    customer_id: int | None = None,
    client_id: str | None = None,
    proposal_id: str | None = None,
    agent_name: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    actor: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query audit log records with customer, status/event, agent, actor, and date-range filters."""
    start_dt = _parse_date_bound(start_date, end_of_day=False)
    end_dt = _parse_date_bound(end_date, end_of_day=True)

    with get_db() as db:
        stmt = select(AuditLogRecord).order_by(desc(AuditLogRecord.created_at))
        if customer_id is not None:
            stmt = stmt.where(AuditLogRecord.customer_id == customer_id)
        if client_id:
            stmt = stmt.where(AuditLogRecord.client_id == client_id)
        if proposal_id:
            stmt = stmt.where(AuditLogRecord.proposal_id == proposal_id)
        if agent_name:
            stmt = stmt.where(AuditLogRecord.agent_name == agent_name)
        if event_type:
            stmt = stmt.where(AuditLogRecord.event_type == event_type)
        if actor:
            stmt = stmt.where(AuditLogRecord.actor.ilike(f"%{actor.strip()}%"))
        if start_dt:
            stmt = stmt.where(AuditLogRecord.created_at >= start_dt)
        if end_dt:
            stmt = stmt.where(AuditLogRecord.created_at <= end_dt)

        # Fetch proposals map when status filtering or enriching
        cust_names = {c.id: c.name for c in db.scalars(select(Customer)).all()}
        rows = db.scalars(stmt.limit(limit * 3 if status else limit)).all()

        prop_ids = {r.proposal_id for r in rows if r.proposal_id}
        props_map: dict[str, ProposalRecord] = {}
        if prop_ids:
            for p in db.scalars(select(ProposalRecord).where(ProposalRecord.proposal_id.in_(prop_ids))).all():
                props_map[p.proposal_id] = p

        from core.outcomes import get_outcome_snapshots_for_proposals

        outcomes_map = get_outcome_snapshots_for_proposals(list(prop_ids))

        results: list[dict[str, Any]] = []
        for r in rows:
            prop = props_map.get(r.proposal_id) if r.proposal_id else None
            prop_status = prop.status if prop else None
            if status and prop_status != status:
                continue
            results.append(
                {
                    "id": r.id,
                    "customer_id": r.customer_id,
                    "customer_name": cust_names.get(r.customer_id, f"Customer #{r.customer_id}"),
                    "event_type": r.event_type,
                    "client_id": r.client_id,
                    "agent_name": r.agent_name,
                    "proposal_id": r.proposal_id,
                    "proposal_title": prop.title if prop else None,
                    "proposal_status": prop_status,
                    "proposal_channel": prop.channel if prop else (r.details or {}).get("channel"),
                    "proposal_action_type": prop.action_type if prop else (r.details or {}).get("action_type"),
                    "decision_notes": prop.decision_notes if prop else (r.details or {}).get("notes"),
                    "thread_id": r.thread_id,
                    "actor": r.actor,
                    "summary": r.summary,
                    "details": r.details,
                    "before_metrics": r.before_metrics,
                    "after_metrics": r.after_metrics,
                    "outcome_snapshots": outcomes_map.get(r.proposal_id or "", {}),
                    "mock": r.mock,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
            )
            if len(results) >= limit:
                break
        return results
