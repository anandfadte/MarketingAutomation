"""LangGraph Orchestrator routing across Phase 1 (SEO & Visibility) and Phase 2/3/5 skeletons."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agents.content_agent import ContentAgent
from agents.google_ads_agent import GoogleAdsAgent
from agents.meta_ads_agent import MetaAdsAgent
from agents.seo_visibility_agent import SEOVisibilityAgent
from core.approval import approval_gate_node
from core.customers import get_customer, record_run_history
from core.state import AgentRoute, AgentState
from db.database import get_checkpointer, get_db
from db.models import RunHistoryRecord

logger = logging.getLogger(__name__)

_seo_agent = SEOVisibilityAgent()
_google_ads_agent = GoogleAdsAgent()
_meta_ads_agent = MetaAdsAgent()
_content_agent = ContentAgent()


def router_node(state: AgentState) -> dict[str, Any]:
    """Normalize target_agent, customer context, and thread identifiers before specialist dispatch."""
    raw_target = (state.get("target_agent") or AgentRoute.SEO_VISIBILITY.value).lower().strip()
    alias_map = {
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
    normalized = alias_map.get(raw_target, AgentRoute.SEO_VISIBILITY.value)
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


def resume_proposal_decision(
    *,
    thread_id: str,
    proposal_id: str,
    decision: str,
    actor: str = "human",
    notes: str | None = None,
    edited_after_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resume a paused LangGraph run after a human Approve/Reject decision."""
    graph = get_orchestrator()
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = graph.get_state(config)
    if not snapshot or not snapshot.next:
        logger.info("Thread '%s' has no active interrupt to resume.", thread_id)
        return None

    from core.approval import list_proposals
    from core.state import ProposalStatus

    staged = [p for p in list_proposals(limit=100) if p.get("thread_id") == thread_id]
    still_pending = [
        p for p in staged if p["proposal_id"] != proposal_id and p["status"] == ProposalStatus.PENDING.value
    ]
    if still_pending:
        logger.info(
            "Thread '%s' still has %d other pending proposal(s); waiting before resuming graph.",
            thread_id,
            len(still_pending),
        )
        return {"thread_id": thread_id, "status": "partially_decided", "remaining_pending": len(still_pending)}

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

    # Mark matching run_history entry as completed
    with get_db() as db:
        from sqlalchemy import select

        run_row = db.scalars(select(RunHistoryRecord).where(RunHistoryRecord.thread_id == thread_id)).first()
        if run_row:
            run_row.status = "completed"
            run_row.completed_at = datetime.now(timezone.utc)

    return {
        "thread_id": thread_id,
        "status": "completed",
        "execution_results": result.get("execution_results", []),
    }
