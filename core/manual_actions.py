"""Approved actions that a person has to carry out, such as changes inside an ad account."""

from __future__ import annotations

from typing import Any

from core.approval import mark_proposal_executed
from core.state import AgentState, ProposalStatus

MESSAGES = {
    "ads_negative_keywords": "Approved. Import the keyword file from the Ads page in Google Ads Editor, or paste "
                             "the list into negative keywords in Google Ads, then mark this done.",
}
DEFAULT = "Approved. Make this change in the ad platform, then mark it done."


def execute_approved(state: AgentState) -> dict[str, Any]:
    results = []
    for p in state.get("proposals") or []:
        if p.get("status") != ProposalStatus.APPROVED.value:
            continue
        outcome = {"manual_required": True, "message": MESSAGES.get(p["action_type"], DEFAULT)}
        mark_proposal_executed(proposal_id=p["proposal_id"], status=ProposalStatus.APPROVED_MANUAL,
                               execution_result=outcome, actor=p.get("decided_by") or "system")
        results.append({"proposal_id": p["proposal_id"], "final_status": ProposalStatus.APPROVED_MANUAL.value, **outcome})
    return {"execution_results": results}
