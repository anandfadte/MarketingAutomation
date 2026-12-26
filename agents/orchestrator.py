"""LangGraph Orchestrator routing across Phase 1 (SEO & Visibility) and Phase 2/3/5 skeletons."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agents.content_agent import ContentAgent
from agents.google_ads_agent import GoogleAdsAgent
from agents.meta_ads_agent import MetaAdsAgent
from agents.seo_visibility_agent import SEOVisibilityAgent
from core.approval import approval_gate_node, is_proposal_on_hold, list_thread_proposals, mark_proposal_executed
from core.customers import get_customer, record_run_history
from core.state import AgentRoute, AgentState, ProposalStatus
from db.database import get_checkpointer, get_db
from db.models import RunHistoryRecord

logger = logging.getLogger(__name__)

_seo_agent = SEOVisibilityAgent()
_google_ads_agent = GoogleAdsAgent()
_meta_ads_agent = MetaAdsAgent()
_content_agent = ContentAgent()


AGENT_ALIASES = {
    "seo": AgentRoute.SEO_VISIBILITY.value,
    "seo_visibility": AgentRoute.SEO_VISIBILITY.value,
    "seo_visibility_agent": AgentRoute.SEO_VISIBILITY.value,
    "weekly_digest": AgentRoute.SEO_VISIBILITY.value,
    "google_ads": AgentRoute.GOOGLE_ADS.value,
    "google_ads_agent": AgentRoute.GOOGLE_ADS.value,
    "meta_ads": AgentRoute.META_ADS.value,
    "meta_ads_agent": AgentRoute.META_ADS.value,
    "content": AgentRoute.CONTENT.value,
    "content_agent": AgentRoute.CONTENT.value,
}


def router_node(state: AgentState) -> dict[str, Any]:
    """Normalize target_agent, customer context, and thread identifiers before specialist dispatch."""
    raw_target = (state.get("target_agent") or AgentRoute.SEO_VISIBILITY.value).lower().strip()
    normalized = AGENT_ALIASES.get(raw_target, AgentRoute.SEO_VISIBILITY.value)
    customer_id = int(state.get("customer_id") or 1)
    cust = get_customer(customer_id)
    customer_name = state.get("customer_name") or (cust["name"] if cust else f"Customer #{customer_id}")
    return {
        "target_agent": normalized,
        "customer_id": customer_id,
        "customer_name": customer_name,
        "client_id": state.get("client_id") or str(customer_id),
        "run_id": state.get("run_id") or str(uuid4()),
        "thread_id": state.get("thread_id") or str(uuid4()),
    }


def _route_to_specialist(state: AgentState) -> str:
    target = state.get("target_agent", AgentRoute.SEO_VISIBILITY.value)
    if target == AgentRoute.GOOGLE_ADS.value:
        return "google_ads_analyze"
    if target == AgentRoute.META_ADS.value:
        return "meta_ads_analyze"
    if target == AgentRoute.CONTENT.value:
        return "content_analyze"
    return "seo_analyze"


def _has_proposals_or_end(state: AgentState) -> str:
    if state.get("proposals"):
        return "approval_gate"
    return END


def _route_to_executor(state: AgentState) -> str:
    target = state.get("target_agent", AgentRoute.SEO_VISIBILITY.value)
    if target == AgentRoute.GOOGLE_ADS.value:
        return "google_ads_execute"
    if target == AgentRoute.META_ADS.value:
        return "meta_ads_execute"
    if target == AgentRoute.CONTENT.value:
        return "content_execute"
    return "seo_execute"


def build_orchestrator_graph(checkpointer=None):
    """Compile the top-level LangGraph StateGraph with shared interrupt() approval gate."""
    builder = StateGraph(AgentState)

    builder.add_node("router", router_node)
    builder.add_node("seo_analyze", _seo_agent.run_analysis)
    builder.add_node("google_ads_analyze", _google_ads_agent.run_analysis)
    builder.add_node("meta_ads_analyze", _meta_ads_agent.run_analysis)
    builder.add_node("content_analyze", _content_agent.run_analysis)

    builder.add_node("approval_gate", approval_gate_node)

    builder.add_node("seo_execute", _seo_agent.execute_approved)
    builder.add_node("google_ads_execute", _google_ads_agent.execute_approved)
    builder.add_node("meta_ads_execute", _meta_ads_agent.execute_approved)
    builder.add_node("content_execute", _content_agent.execute_approved)

    builder.add_edge(START, "router")
    builder.add_conditional_edges(
        "router",
        _route_to_specialist,
        {
            "seo_analyze": "seo_analyze",
            "google_ads_analyze": "google_ads_analyze",
            "meta_ads_analyze": "meta_ads_analyze",
            "content_analyze": "content_analyze",
        },
    )

    for analyze_node in ("seo_analyze", "google_ads_analyze", "meta_ads_analyze", "content_analyze"):
        builder.add_conditional_edges(
            analyze_node,
            _has_proposals_or_end,
            {"approval_gate": "approval_gate", END: END},
        )

    builder.add_conditional_edges(
        "approval_gate",
        _route_to_executor,
        {
            "seo_execute": "seo_execute",
            "google_ads_execute": "google_ads_execute",
            "meta_ads_execute": "meta_ads_execute",
            "content_execute": "content_execute",
        },
    )

    for exec_node in ("seo_execute", "google_ads_execute", "meta_ads_execute", "content_execute"):
        builder.add_edge(exec_node, END)

    return builder.compile(checkpointer=checkpointer or get_checkpointer())


_compiled_graph = None


def get_orchestrator():
    """Return cached compiled orchestrator graph."""
    global _compiled_graph
    if _compiled_graph is None:
        _compiled_graph = build_orchestrator_graph()
    return _compiled_graph


def reset_orchestrator() -> None:
    """Reset cached graph (used when resetting DB/checkpointer in tests)."""
    global _compiled_graph
    _compiled_graph = None


def run_agent_workflow(
    *,
    target_agent: str,
    customer_id: int = 1,
    client_id: str | None = None,
    task_type: str = "full_run",
    params: dict[str, Any] | None = None,
    thread_id: str | None = None,
    scheduled: bool = False,
) -> dict[str, Any]:
    """Invoke the LangGraph orchestrator scoped to one customer; pauses at `approval_gate` if proposals are staged."""
    cust = get_customer(customer_id)
    if cust is None:
        raise KeyError(f"Customer {customer_id} not found.")
    customer_name = cust["name"]

    started_at = datetime.now(timezone.utc)
    tid = thread_id or f"c{customer_id}-{target_agent}-{uuid4()}"
    run_id = str(uuid4())
    graph = get_orchestrator()
    config = {"configurable": {"thread_id": tid}}

    initial_state: AgentState = {
        "run_id": run_id,
        "thread_id": tid,
        "customer_id": customer_id,
        "customer_name": customer_name,
        "client_id": client_id or f"customer-{customer_id}",
        "target_agent": target_agent,
        "task_type": task_type,
        "params": params or {},
    }

    result = graph.invoke(initial_state, config=config)
    snapshot = graph.get_state(config)
    interrupted = bool(snapshot and snapshot.next)
    status = "awaiting_approval" if interrupted else "completed"
    normalized_agent = result.get("target_agent", target_agent)
    proposals = result.get("proposals", [])

    record_run_history(
        run_id=run_id,
        customer_id=customer_id,
        thread_id=tid,
        agent_name=normalized_agent,
        task_type=task_type,
        status=status,
        digest_markdown=result.get("digest_markdown", ""),
        insights=result.get("insights", []),
        errors=result.get("errors", []),
        mock=bool(result.get("mock", False)),
        proposal_count=len(proposals),
        scheduled=scheduled,
        started_at=started_at,
    )

    return {
        "run_id": run_id,
        "thread_id": tid,
        "customer_id": customer_id,
        "customer_name": customer_name,
        "target_agent": normalized_agent,
        "client_id": initial_state["client_id"],
        "status": status,
        "interrupted": interrupted,
        "mock": bool(result.get("mock", False)),
        "insights": result.get("insights", []),
        "proposals": proposals,
        "digest_markdown": result.get("digest_markdown", ""),
        "errors": result.get("errors", []),
    }


# One decision is carried out at a time, so two approvals on the same run cannot both execute it.
_resume_lock = threading.Lock()


def resume_proposal_decision(
    *,
    thread_id: str,
    proposal_id: str,
    decision: str,
    actor: str = "human",
    notes: str | None = None,
    edited_after_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resume a paused LangGraph run after a human Approve/Reject decision.

    Call after `record_decision`. Returns None when there is nothing left to do.
    """
    with _resume_lock:
        graph = get_orchestrator()
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = graph.get_state(config)
        staged = list_thread_proposals(thread_id)
        approved = [p for p in staged if p["status"] == ProposalStatus.APPROVED.value]
        all_decided = not any(p["status"] == ProposalStatus.PENDING.value for p in staged)
        if all_decided and any(is_proposal_on_hold(p) for p in approved):
            return _withhold_while_paused(thread_id, approved)
        if not snapshot or not snapshot.next:
            return _finish_without_checkpoint(thread_id, staged)

        still_pending = [
            p for p in staged if p["proposal_id"] != proposal_id and p["status"] == ProposalStatus.PENDING.value
        ]
        if still_pending:
            return _partially_decided(thread_id, len(still_pending))

        decisions_payload = [
            {
                "proposal_id": p["proposal_id"],
                "decision": decision if p["proposal_id"] == proposal_id else (
                    "approve" if p["status"] == ProposalStatus.APPROVED.value else "reject"
                ),
                "actor": actor if p["proposal_id"] == proposal_id else (p.get("decided_by") or actor),
                "notes": notes if p["proposal_id"] == proposal_id else p.get("decision_notes"),
                "edited_after_state": edited_after_state if p["proposal_id"] == proposal_id else None,
            }
            for p in staged
        ]

        result = graph.invoke(Command(resume={"decisions": decisions_payload}), config=config)
        _mark_run_completed(thread_id)
        return {
            "thread_id": thread_id,
            "status": "completed",
            "execution_results": result.get("execution_results", []),
        }


def _withhold_while_paused(thread_id: str, approved: list[dict[str, Any]]) -> dict[str, Any]:
    """Close a run without publishing: something was approved, then the client was paused."""
    results: list[dict[str, Any]] = []
    for prop in approved:
        outcome = {
            "success": False,
            "manual_required": True,
            "message": "Not published: the client was paused. Run the check again once the client is active.",
        }
        mark_proposal_executed(
            proposal_id=prop["proposal_id"],
            status=ProposalStatus.FAILED,
            execution_result=outcome,
            actor="system",
        )
        results.append({"proposal_id": prop["proposal_id"], "final_status": ProposalStatus.FAILED.value, **outcome})
    _mark_run_completed(thread_id)
    return {"thread_id": thread_id, "status": "withheld_client_paused", "execution_results": results}


def _partially_decided(thread_id: str, remaining: int) -> dict[str, Any]:
    logger.info("Thread '%s' still has %d pending proposal(s); waiting before executing.", thread_id, remaining)
    return {"thread_id": thread_id, "status": "partially_decided", "remaining_pending": remaining}


def _mark_run_completed(thread_id: str) -> bool:
    """Close the run_history entry. Returns True if it was still waiting for approval."""
    from sqlalchemy import select

    with get_db() as db:
        run_row = db.scalars(select(RunHistoryRecord).where(RunHistoryRecord.thread_id == thread_id)).first()
        if run_row is None or run_row.status != "awaiting_approval":
            return False
        run_row.status = "completed"
        run_row.completed_at = datetime.now(timezone.utc)
        return True


def _finish_without_checkpoint(thread_id: str, staged: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Finish an approval whose paused workflow is gone.

    The in-memory checkpointer used with SQLite does not survive a restart. Everything execution
    needs is stored on the proposal rows, so approved proposals run from there.
    """
    pending = [p for p in staged if p["status"] == ProposalStatus.PENDING.value]
    if pending:
        return _partially_decided(thread_id, len(pending))

    approved = [p for p in staged if p["status"] == ProposalStatus.APPROVED.value]
    was_waiting = bool(staged) and _mark_run_completed(thread_id)
    if not approved and not was_waiting:
        logger.info("Thread '%s' has nothing left to execute.", thread_id)
        return None

    from core.ads_analysis import AGENT_NAME as ADS_ANALYST
    from core.content_studio import AGENT_NAME as CONTENT_WRITER
    from core.content_studio import execute_approved as execute_page
    from core.manual_actions import execute_approved as execute_by_hand

    direct = {ADS_ANALYST: execute_by_hand, CONTENT_WRITER: execute_page}  # staged without a workflow
    executors = {
        AgentRoute.SEO_VISIBILITY.value: _seo_agent.execute_approved,
        AgentRoute.GOOGLE_ADS.value: _google_ads_agent.execute_approved,
        AgentRoute.META_ADS.value: _meta_ads_agent.execute_approved,
        AgentRoute.CONTENT.value: _content_agent.execute_approved,
    }
    results: list[dict[str, Any]] = []
    for prop in approved:  # one at a time, so a failure is recorded against the right proposal
        try:
            execute = direct.get(prop["agent_name"]) or executors[AGENT_ALIASES[prop["agent_name"]]]
            outcome = execute({"customer_id": prop["customer_id"], "proposals": [prop]})
            results.extend(outcome.get("execution_results", []))
        except Exception as exc:
            logger.exception("Executing approved proposal %s failed.", prop["proposal_id"])
            current = next(p for p in list_thread_proposals(thread_id) if p["proposal_id"] == prop["proposal_id"])
            if current["status"] != ProposalStatus.APPROVED.value:
                continue  # already recorded as executed; only a follow-up step failed
            failure = {
                "success": False,
                "manual_required": True,
                "message": f"Approved, but it could not be carried out ({exc}). Apply it by hand.",
            }
            mark_proposal_executed(
                proposal_id=prop["proposal_id"],
                status=ProposalStatus.FAILED,
                execution_result=failure,
                actor=prop.get("decided_by") or "system",
            )
            results.append({"proposal_id": prop["proposal_id"], "final_status": ProposalStatus.FAILED.value, **failure})

    return {"thread_id": thread_id, "status": "completed", "execution_results": results}
