"""Shared LangGraph state schema and Proposal models used by all agents."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, TypedDict
from uuid import uuid4

from pydantic import BaseModel, Field


class ProposalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    APPROVED_MANUAL = "approved_manual"
    FAILED = "failed"


class AgentRoute(str, Enum):
    SEO_VISIBILITY = "seo_visibility"
    GOOGLE_ADS = "google_ads"
    META_ADS = "meta_ads"
    CONTENT = "content"


class Proposal(BaseModel):
    """Structured, diffable change proposal gated by human approval."""

    proposal_id: str = Field(default_factory=lambda: str(uuid4()))
    customer_id: int = 1
    customer_name: str = ""
    thread_id: str = ""
    client_id: str = "default-client"
    agent_name: str
    channel: str
    action_type: str
    title: str
    summary: str
    rationale: str = ""
    before_state: dict[str, Any] = Field(default_factory=dict)
    after_state: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    impact_estimate: str = ""
    confidence: float = 0.8
    mock: bool = False
    status: ProposalStatus = ProposalStatus.PENDING
    decided_by: str | None = None
    decision_notes: str | None = None
    execution_result: dict[str, Any] | None = None
    telegram_message_id: int | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def to_diff_text(self) -> str:
        """Render concise before -> after diff lines."""
        keys = sorted(set(self.before_state.keys()) | set(self.after_state.keys()))
        if not keys:
            return "No field-level diff (advisory / draft action)."
        lines: list[str] = []
        for k in keys:
            before_val = self.before_state.get(k, "<none>")
            after_val = self.after_state.get(k, "<none>")
            lines.append(f"- {k}: {before_val} -> {after_val}")
        return "\n".join(lines)


class AgentState(TypedDict, total=False):
    """Shared LangGraph state across the orchestrator and all specialist agents."""

    run_id: str
    thread_id: str
    customer_id: int
    customer_name: str
    client_id: str
    target_agent: str
    task_type: str
    params: dict[str, Any]
    signals: dict[str, Any]
    insights: list[dict[str, Any]]
    proposals: list[dict[str, Any]]
    approval_decisions: list[dict[str, Any]]
    execution_results: list[dict[str, Any]]
    digest_markdown: str
    mock: bool
    errors: list[str]
