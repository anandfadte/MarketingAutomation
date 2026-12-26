"""Human-in-the-loop approval gate shared by every agent (real and skeleton).

Uses LangGraph's native `interrupt()` primitive to pause execution until a human
approves, edits, or rejects each proposal via Telegram or the REST API.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from langgraph.types import interrupt
from sqlalchemy import desc, select, update

from core.audit_log import log_event
from core.brand import block_message, check_draft
from core.state import AgentState, Proposal, ProposalStatus
from db.database import get_db
from db.models import ClientWorkspace, Customer, CustomerIntegration, ProposalRecord, ReviewReplyProposal

logger = logging.getLogger(__name__)


class ProposalAlreadyDecided(ValueError):
    """Raised when someone tries to decide a proposal that is no longer pending."""


class ApprovalBlocked(ValueError):
    """A rule stops this approval. The proposal stays pending."""


class ClientPaused(ApprovalBlocked):
    """Raised when someone tries to approve something for a paused client."""


class GuardrailBlocked(ApprovalBlocked):
    """Raised when the draft breaks one of the client's brand rules."""


PAUSED_MESSAGE = "This client is paused, so nothing can be approved or published. Reactivate the client first."


def is_proposal_on_hold(proposal: dict[str, Any]) -> bool:
    """True while the client, or the proposal's channel, is paused."""
    return is_client_paused(proposal["client_id"], proposal["channel"], customer_id=proposal["customer_id"])


def _enforce_guardrails(proposal: dict[str, Any], edited: dict[str, Any] | None, actor: str) -> None:
    result = check_draft(proposal["customer_id"], {**proposal["after_state"], **(edited or {})})
    if result["status"] != "blocked":
        return
    message = block_message(result)
    log_event(
        event_type="guardrail_blocked",
        customer_id=proposal["customer_id"],
        client_id=proposal["client_id"],
        agent_name=proposal["agent_name"],
        proposal_id=proposal["proposal_id"],
        thread_id=proposal["thread_id"],
        actor=actor,
        summary=f"[{proposal['customer_name']}] Approval of '{proposal['title']}' stopped. {message}",
        details={"violations": result["violations"]},
        mock=proposal["mock"],
    )
    raise GuardrailBlocked(message)


def is_client_paused(
    client_id: str,
    channel: str | None = None,
    *,
    customer_id: int | None = None,
) -> bool:
    """Check the per-customer (and legacy per-client) / per-channel kill switch."""
    with get_db() as db:
        if customer_id is not None:
            cust = db.get(Customer, customer_id)
            if cust is not None and cust.status == "paused":
                return True
            integ = db.scalars(
                select(CustomerIntegration).where(CustomerIntegration.customer_id == customer_id)
            ).first()
            if integ and channel and channel in (integ.paused_channels or []):
                return True

        client = db.get(ClientWorkspace, client_id)
        if client is not None:
            if client.is_paused:
                return True
            if channel and channel in (client.paused_channels or []):
                return True
    return False


def _resolve_customer_name(customer_id: int) -> str:
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        return cust.name if cust else f"Customer #{customer_id}"


_STILL_OPEN = {"pending", "approved", "approved_manual"}
REDRAFT_AFTER_DAYS = 30


def already_drafted(customer_id: int) -> set[tuple[str, str]]:
    """(action_type, target) pairs that must not be drafted again.

    A page or file is left alone while a draft for it is open, and for 30 days after it was
    decided. A review gets one reply draft, ever.
    """
    recent = datetime.now(timezone.utc) - timedelta(days=REDRAFT_AFTER_DAYS)
    taken: set[tuple[str, str]] = set()
    with get_db() as db:
        for r in db.scalars(select(ProposalRecord).where(ProposalRecord.customer_id == customer_id)).all():
            payload = r.payload or {}
            if r.action_type == "review_reply":
                if payload.get("review_id"):
                    taken.add(("review_reply", str(payload["review_id"])))
                continue
            updated = r.updated_at or r.created_at
            if updated and updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if r.status in _STILL_OPEN or (r.status != "failed" and updated and updated >= recent):
                target = payload.get("url") or payload.get("llms_txt_url")
                if target:
                    taken.add((r.action_type, str(target)))
        for r in db.scalars(select(ReviewReplyProposal).where(ReviewReplyProposal.customer_id == customer_id)).all():
            taken.add(("review_reply", str(r.review_id)))
    return taken


def persist_proposal(proposal: Proposal) -> Proposal:
    """Save or update a Proposal in the database."""
    with get_db() as db:
        existing = db.get(ProposalRecord, proposal.proposal_id)
        if existing is None:
            record = ProposalRecord(
                proposal_id=proposal.proposal_id,
                customer_id=proposal.customer_id,
                thread_id=proposal.thread_id,
                client_id=proposal.client_id,
                agent_name=proposal.agent_name,
                channel=proposal.channel,
                action_type=proposal.action_type,
                title=proposal.title,
                summary=proposal.summary,
                rationale=proposal.rationale,
                before_state=proposal.before_state,
                after_state=proposal.after_state,
                payload=proposal.payload,
                impact_estimate=proposal.impact_estimate,
                confidence=proposal.confidence,
                mock=proposal.mock,
                status=proposal.status.value,
                decided_by=proposal.decided_by,
                decision_notes=proposal.decision_notes,
                execution_result=proposal.execution_result,
                telegram_message_id=proposal.telegram_message_id,
            )
            db.add(record)
        else:
            existing.status = proposal.status.value
            existing.after_state = proposal.after_state
            existing.payload = proposal.payload
            existing.decided_by = proposal.decided_by
            existing.decision_notes = proposal.decision_notes
            existing.execution_result = proposal.execution_result
            existing.telegram_message_id = proposal.telegram_message_id
            existing.updated_at = datetime.now(timezone.utc)
    return proposal


def stage_proposal(p: Proposal) -> Proposal:
    """Put a new proposal in the approval queue: save it, log it and send it to Telegram, once."""
    if get_proposal(p.proposal_id) is not None:
        return p
    if not p.customer_name:
        p.customer_name = _resolve_customer_name(p.customer_id)
    persist_proposal(p)
    log_event(
        event_type="proposal_created",
        customer_id=p.customer_id,
        client_id=p.client_id,
        agent_name=p.agent_name,
        proposal_id=p.proposal_id,
        thread_id=p.thread_id,
        actor=p.agent_name,
        summary=f"[{p.customer_name}] Proposed: {p.title}",
        details={"action_type": p.action_type, "channel": p.channel},
        before_metrics=p.before_state,
        after_metrics=p.after_state,
        mock=p.mock,
    )
    from connectors.telegram import TelegramApprovalConnector

    msg_id = TelegramApprovalConnector().send_proposal_sync(p)
    if msg_id is not None:
        p.telegram_message_id = msg_id
        persist_proposal(p)
    return p


def get_proposal(proposal_id: str) -> dict[str, Any] | None:
    """Fetch a single proposal dictionary by ID."""
    with get_db() as db:
        rec = db.get(ProposalRecord, proposal_id)
        if rec is None:
            return None
        cust = db.get(Customer, rec.customer_id)
        return _record_to_dict(rec, customer_name=cust.name if cust else "")


def list_proposals(
    *,
    customer_id: int | None = None,
    client_id: str | None = None,
    status: str | None = None,
    agent_name: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List proposals ordered newest first, optionally filtered by customer_id."""
    with get_db() as db:
        stmt = select(ProposalRecord).order_by(desc(ProposalRecord.created_at)).limit(limit)
        if customer_id is not None:
            stmt = stmt.where(ProposalRecord.customer_id == customer_id)
        if client_id:
            stmt = stmt.where(ProposalRecord.client_id == client_id)
        if status:
            stmt = stmt.where(ProposalRecord.status == status)
        if agent_name:
            stmt = stmt.where(ProposalRecord.agent_name == agent_name)
        rows = db.scalars(stmt).all()
        cust_names = {c.id: c.name for c in db.scalars(select(Customer)).all()}
        return [_record_to_dict(r, customer_name=cust_names.get(r.customer_id, "")) for r in rows]


def list_thread_proposals(thread_id: str) -> list[dict[str, Any]]:
    """Every proposal staged by one workflow run, however old."""
    with get_db() as db:
        rows = db.scalars(
            select(ProposalRecord).where(ProposalRecord.thread_id == thread_id).order_by(ProposalRecord.created_at)
        ).all()
        cust_names = {c.id: c.name for c in db.scalars(select(Customer)).all()}
        return [_record_to_dict(r, customer_name=cust_names.get(r.customer_id, "")) for r in rows]


def record_decision(
    *,
    proposal_id: str,
    decision: str,
    actor: str = "human",
    notes: str | None = None,
    edited_after_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update a proposal's approval status in Postgres and write an audit log entry."""
    normalized = decision.lower().strip()
    if normalized not in {"approve", "approved", "reject", "rejected", "edit"}:
        raise ValueError(f"Unsupported decision '{decision}'. Expected approve, reject, or edit.")

    new_status = ProposalStatus.REJECTED if normalized in {"reject", "rejected"} else ProposalStatus.APPROVED

    if new_status == ProposalStatus.APPROVED:  # rejecting stays possible while paused
        current = get_proposal(proposal_id)
        if current and current["status"] == ProposalStatus.PENDING.value:
            if is_proposal_on_hold(current):
                raise ClientPaused(PAUSED_MESSAGE)
            _enforce_guardrails(current, edited_after_state, actor)

    with get_db() as db:
        rec = db.get(ProposalRecord, proposal_id)
        if rec is None:
            raise KeyError(f"Proposal '{proposal_id}' not found.")
        # Claim the proposal in one statement, so two decisions arriving together cannot both win.
        claimed = db.execute(
            update(ProposalRecord)
            .where(ProposalRecord.proposal_id == proposal_id, ProposalRecord.status == ProposalStatus.PENDING.value)
            .values(status=new_status.value)
        )
        if claimed.rowcount != 1:
            db.refresh(rec)
            raise ProposalAlreadyDecided(f"Proposal '{proposal_id}' is already in status '{rec.status}'.")

        rec.status = new_status.value
        rec.decided_by = actor
        rec.decision_notes = notes
        if edited_after_state:
            rec.after_state = {**(rec.after_state or {}), **edited_after_state}
            rec.payload = {**(rec.payload or {}), **edited_after_state}
            # Publishing reads these names, so an edit must reach them too.
            for shown, published in (("review_reply", "reply_text"), ("llms_txt", "llms_txt_content")):
                if shown in edited_after_state:
                    rec.payload = {**rec.payload, published: edited_after_state[shown]}
        rec.updated_at = datetime.now(timezone.utc)
        cust = db.get(Customer, rec.customer_id)
        snapshot = _record_to_dict(rec, customer_name=cust.name if cust else "")

    note_suffix = f" Reason: {notes}" if notes else ""
    log_event(
        event_type=f"proposal_{new_status.value}",
        customer_id=snapshot["customer_id"],
        client_id=snapshot["client_id"],
        agent_name=snapshot["agent_name"],
        proposal_id=proposal_id,
        thread_id=snapshot["thread_id"],
        actor=actor,
        summary=f"[{snapshot['customer_name']}] Proposal '{snapshot['title']}' {new_status.value} by {actor}.{note_suffix}",
        details={
            "notes": notes,
            "edited": bool(edited_after_state),
            "edited_after_state": edited_after_state,
        },
        before_metrics=snapshot.get("before_state"),
        after_metrics=snapshot.get("after_state"),
        mock=snapshot["mock"],
    )
    return snapshot


def mark_proposal_executed(
    *,
    proposal_id: str,
    status: ProposalStatus,
    execution_result: dict[str, Any],
    actor: str = "system",
) -> dict[str, Any]:
    """Persist execution outcome and write an audit entry."""
    with get_db() as db:
        rec = db.get(ProposalRecord, proposal_id)
        if rec is None:
            raise KeyError(f"Proposal '{proposal_id}' not found.")
        rec.status = status.value
        rec.execution_result = execution_result
        rec.updated_at = datetime.now(timezone.utc)
        cust = db.get(Customer, rec.customer_id)
        snapshot = _record_to_dict(rec, customer_name=cust.name if cust else "")

    log_event(
        event_type=f"proposal_{status.value}",
        customer_id=snapshot["customer_id"],
        client_id=snapshot["client_id"],
        agent_name=snapshot["agent_name"],
        proposal_id=proposal_id,
        thread_id=snapshot["thread_id"],
        actor=actor,
        summary=f"[{snapshot['customer_name']}] Proposal '{snapshot['title']}' -> {status.value}.",
        details=execution_result,
        before_metrics=snapshot.get("before_state"),
        after_metrics=snapshot.get("after_state"),
        mock=snapshot["mock"],
    )
    return snapshot


def approval_gate_node(state: AgentState) -> dict[str, Any]:
    """LangGraph node that persists proposals, notifies Telegram, and pauses via `interrupt()`."""
    raw_proposals = state.get("proposals") or []
    if not raw_proposals:
        return {"approval_decisions": []}

    thread_id = state.get("thread_id", "")
    customer_id = int(state.get("customer_id") or 1)
    customer_name = state.get("customer_name") or _resolve_customer_name(customer_id)
    client_id = state.get("client_id") or str(customer_id)

    pending_payloads: list[dict[str, Any]] = []

    for p_dict in raw_proposals:
        p = Proposal(
            **{
                **p_dict,
                "customer_id": int(p_dict.get("customer_id") or customer_id),
                "customer_name": p_dict.get("customer_name") or customer_name,
                "thread_id": p_dict.get("thread_id") or thread_id,
                "client_id": p_dict.get("client_id") or client_id,
            }
        )
        # LangGraph replays nodes from the top on interrupt() resume; stage_proposal only acts once.
        stage_proposal(p)

        pending_payloads.append(
            {
                "proposal_id": p.proposal_id,
                "customer_id": p.customer_id,
                "customer_name": p.customer_name,
                "agent_name": p.agent_name,
                "channel": p.channel,
                "action_type": p.action_type,
                "title": p.title,
                "mock": p.mock,
            }
        )

    resume_value = interrupt(
        {
            "message": "Awaiting human approval for staged proposals.",
            "thread_id": thread_id,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "proposals": pending_payloads,
        }
    )

    decisions: list[dict[str, Any]] = []
    if isinstance(resume_value, dict):
        if "decisions" in resume_value and isinstance(resume_value["decisions"], list):
            decisions = resume_value["decisions"]
        elif "proposal_id" in resume_value and "decision" in resume_value:
            decisions = [resume_value]
    elif isinstance(resume_value, list):
        decisions = resume_value

    decision_map = {d["proposal_id"]: d for d in decisions if "proposal_id" in d}
    updated_proposals: list[dict[str, Any]] = []

    for p_dict in raw_proposals:
        pid = p_dict["proposal_id"]
        d = decision_map.get(pid)
        db_prop = get_proposal(pid)
        if d:
            if db_prop and db_prop["status"] == ProposalStatus.PENDING.value:
                db_prop = record_decision(
                    proposal_id=pid,
                    decision=d.get("decision", "reject"),
                    actor=d.get("actor", "human"),
                    notes=d.get("notes"),
                    edited_after_state=d.get("edited_after_state"),
                )
        if db_prop:
            updated_proposals.append(db_prop)
        else:
            updated_proposals.append(p_dict)

    return {
        "proposals": updated_proposals,
        "approval_decisions": decisions,
    }


def _record_to_dict(rec: ProposalRecord, *, customer_name: str = "") -> dict[str, Any]:
    return {
        "proposal_id": rec.proposal_id,
        "customer_id": rec.customer_id,
        "customer_name": customer_name or f"Customer #{rec.customer_id}",
        "thread_id": rec.thread_id,
        "client_id": rec.client_id,
        "agent_name": rec.agent_name,
        "channel": rec.channel,
        "action_type": rec.action_type,
        "title": rec.title,
        "summary": rec.summary,
        "rationale": rec.rationale,
        "before_state": rec.before_state or {},
        "after_state": rec.after_state or {},
        "payload": rec.payload or {},
        "impact_estimate": rec.impact_estimate,
        "confidence": rec.confidence,
        "mock": rec.mock,
        "status": rec.status,
        "decided_by": rec.decided_by,
        "decision_notes": rec.decision_notes,
        "execution_result": rec.execution_result,
        "telegram_message_id": rec.telegram_message_id,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }
