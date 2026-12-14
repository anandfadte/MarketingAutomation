"""Content & Email Agent (SKELETON — Phase 5 stand-in for social posts & nurture emails)."""

from __future__ import annotations

from typing import Any

from core.approval import is_client_paused, mark_proposal_executed
from core.audit_log import log_event
from core.customers import get_customer
from core.state import AgentState, Proposal, ProposalStatus


class ContentAgent:
    """Phase 5 placeholder agent exposing mock social post and nurture email proposals."""

    agent_name = "content_agent"

    def run_analysis(self, state: AgentState) -> dict[str, Any]:
        customer_id = int(state.get("customer_id") or 1)
        cust = get_customer(customer_id)
        customer_name = state.get("customer_name") or (cust["name"] if cust else f"Customer #{customer_id}")
        client_id = state.get("client_id") or str(customer_id)
        thread_id = state.get("thread_id") or state.get("run_id") or "content-run"

        if is_client_paused(client_id, "content", customer_id=customer_id):
            msg = f"[{customer_name}] Customer or 'content' channel is paused."
            return {"insights": [], "proposals": [], "digest_markdown": msg, "mock": True, "errors": [msg]}

        social_proposal = Proposal(
            customer_id=customer_id,
            customer_name=customer_name,
            thread_id=thread_id,
            client_id=client_id,
            agent_name=self.agent_name,
            channel="content",
            action_type="social_post_draft",
            title="[DEMO DATA] Draft Instagram & LinkedIn post (Phase 5 placeholder)",
            summary=(
                f"Example for {customer_name}: a draft Instagram caption and carousel brief would appear here once "
                "the unified social connector (Ayrshare/Zernio) is built."
            ),
            rationale="Placeholder demonstrating how organic social drafts enter the same approval queue.",
            before_state={"social_post": "(no post scheduled)"},
            after_state={
                "social_post": (
                    "Example: a draft Instagram caption would appear here once the social connector is built."
                )
            },
            payload={"platform": "instagram", "placeholder": True},
            impact_estimate="Coming in Phase 5 (placeholder)",
            confidence=0.5,
            mock=True,
        )

        email_proposal = Proposal(
            customer_id=customer_id,
            customer_name=customer_name,
            thread_id=thread_id,
            client_id=client_id,
            agent_name=self.agent_name,
            channel="email_crm",
            action_type="nurture_email_draft",
            title="[DEMO DATA] Draft lead-nurture email (Phase 5 placeholder)",
            summary=(
                f"Example for {customer_name}: a draft 3-step nurture email would appear here once the CRM/email "
                "connector (HubSpot/Mailchimp/Klaviyo) is built."
            ),
            rationale="Placeholder demonstrating how email/CRM drafts pass through human sign-off.",
            before_state={"email_campaign": "(not drafted)"},
            after_state={
                "email_subject": f"Example: Quick follow-up from {customer_name}",
                "email_body": "Example: a draft nurture email body would appear here once the CRM connector is built.",
            },
            payload={"crm_provider": "placeholder", "placeholder": True},
            impact_estimate="Coming in Phase 5 (placeholder)",
            confidence=0.5,
            mock=True,
        )

        digest = "\n".join(
            [
                f"[DEMO DATA] Content & Email Skeleton — {customer_name}",
                "- Social posting & Email/CRM are Phase 5 placeholders (CONTENT_LIVE=false).",
                "- Reputation & GEO are live in Phase 1 (seo_visibility_agent).",
                "Staged 2 placeholder proposals for demo walkthrough.",
            ]
        )

        log_event(
            event_type="content_demo_proposals_created",
            customer_id=customer_id,
            client_id=client_id,
            agent_name=self.agent_name,
            thread_id=thread_id,
            summary=f"[{customer_name}] [DEMO DATA] Content/Email Phase 5 skeleton staged 2 placeholder proposals.",
            mock=True,
        )

        return {
            "signals": {"mock": True, "placeholder": True},
            "insights": [
                {
                    "type": "content_placeholder",
                    "mock": True,
                    "summary": "Phase 5 content/email placeholder active (no live social/CRM connector yet).",
                }
            ],
            "proposals": [
                social_proposal.model_dump(mode="json"),
                email_proposal.model_dump(mode="json"),
            ],
            "digest_markdown": digest,
            "mock": True,
            "errors": [],
        }

    def execute_approved(self, state: AgentState) -> dict[str, Any]:
        proposals = state.get("proposals") or []
        results: list[dict[str, Any]] = []
        for p_dict in proposals:
            pid = p_dict["proposal_id"]
            if p_dict.get("status") != ProposalStatus.APPROVED.value:
                results.append({"proposal_id": pid, "status": p_dict.get("status"), "skipped": True})
                continue

            res_dict = {
                "success": True,
                "mock": True,
                "message": f"[DEMO DATA] Simulated Phase 5 execution for '{p_dict['action_type']}'.",
            }
            mark_proposal_executed(
                proposal_id=pid,
                status=ProposalStatus.EXECUTED,
                execution_result=res_dict,
                actor=p_dict.get("decided_by") or "system",
            )
            results.append({"proposal_id": pid, "final_status": ProposalStatus.EXECUTED.value, **res_dict})
        return {"execution_results": results}
