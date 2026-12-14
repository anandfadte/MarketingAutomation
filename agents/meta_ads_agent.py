"""Meta Ads Agent (SKELETON — Phase 3 mock-backed interface wired into approval loop)."""

from __future__ import annotations

from typing import Any

from connectors.meta_marketing_mock import MetaMarketingMockConnector
from core.approval import is_client_paused, mark_proposal_executed
from core.audit_log import log_event
from core.customers import get_customer, get_customer_integrations
from core.state import AgentState, Proposal, ProposalStatus


class MetaAdsAgent:
    """Analyzes Meta Ads Insights fixtures and stages approval-gated proposals."""

    agent_name = "meta_ads_agent"

    def __init__(self, connector: MetaMarketingMockConnector | None = None) -> None:
        self.connector = connector or MetaMarketingMockConnector()

    def run_analysis(self, state: AgentState) -> dict[str, Any]:
        customer_id = int(state.get("customer_id") or 1)
        cust = get_customer(customer_id)
        customer_name = state.get("customer_name") or (cust["name"] if cust else f"Customer #{customer_id}")
        client_id = state.get("client_id") or str(customer_id)
        thread_id = state.get("thread_id") or state.get("run_id") or "meta-ads-run"
        params = state.get("params") or {}

        if is_client_paused(client_id, "meta_ads", customer_id=customer_id):
            msg = f"[{customer_name}] Customer or 'meta_ads' channel is paused."
            return {"insights": [], "proposals": [], "digest_markdown": msg, "mock": True, "errors": [msg]}

        cfg = get_customer_integrations(customer_id)
        ad_account_id = params.get("ad_account_id") or cfg.get("meta_ad_account_id") or "act_987654321"
        data = self.connector.fetch_data(ad_account_id=ad_account_id)
        ad_sets = data.get("ad_sets", [])

        insights: list[dict[str, Any]] = []
        proposals: list[Proposal] = []

        fatigued = [a for a in ad_sets if a.get("frequency", 0) >= 3.0 or a.get("roas", 0) < 1.2]
        winners = sorted(ad_sets, key=lambda a: a.get("roas", 0), reverse=True)

        if fatigued and winners:
            weak = fatigued[0]
            strong = winners[0]
            cut_amount = round(weak["daily_budget_usd"] * 0.4, 2)
            new_weak_budget = round(weak["daily_budget_usd"] - cut_amount, 2)
            new_strong_budget = round(strong["daily_budget_usd"] + cut_amount, 2)

            insights.append(
                {
                    "type": "meta_creative_fatigue",
                    "mock": True,
                    "summary": (
                        f"[DEMO DATA] Ad set '{weak['adset_name']}' frequency reached {weak['frequency']} "
                        f"with CTR {weak['ctr']*100:.2f}% and CPA ${weak['cpa_usd']:.2f}."
                    ),
                }
            )

            proposals.append(
                Proposal(
                    customer_id=customer_id,
                    customer_name=customer_name,
                    thread_id=thread_id,
                    client_id=client_id,
                    agent_name=self.agent_name,
                    channel="meta_ads",
                    action_type="adset_budget_adjustment",
                    title=f"[DEMO DATA] Trim fatigued ad set '{weak['adset_name']}' and boost '{strong['adset_name']}'",
                    summary=(
                        f"Reduce daily budget on fatigued ad set (${weak['cpa_usd']:.2f} CPA, freq {weak['frequency']}) "
                        f"by ${cut_amount:.2f}/day and shift to retargeting ({strong['roas']}x ROAS)."
                    ),
                    rationale="High frequency (>3.0) with sub-1.0x ROAS signals audience/creative fatigue.",
                    before_state={
                        f"{weak['adset_name']} daily_budget_usd": weak["daily_budget_usd"],
                        f"{strong['adset_name']} daily_budget_usd": strong["daily_budget_usd"],
                    },
                    after_state={
                        f"{weak['adset_name']} daily_budget_usd": new_weak_budget,
                        f"{strong['adset_name']} daily_budget_usd": new_strong_budget,
                    },
                    payload={
                        "adset_id": weak["adset_id"],
                        "boost_adset_id": strong["adset_id"],
                        "new_weak_budget_usd": new_weak_budget,
                        "new_strong_budget_usd": new_strong_budget,
                    },
                    impact_estimate="Estimated +22% ROAS recovery across Meta account (demo fixture)",
                    confidence=0.79,
                    mock=True,
                )
            )

        digest = "\n".join(
            [
                f"[DEMO DATA] Meta Ads Skeleton Summary — {customer_name}",
                f"Ad sets evaluated: {len(ad_sets)} | Pending App Review: write actions mocked",
                *[i["summary"] for i in insights],
                f"Staged proposals: {len(proposals)}",
            ]
        )

        log_event(
            event_type="meta_ads_demo_analysis",
            customer_id=customer_id,
            client_id=client_id,
            agent_name=self.agent_name,
            thread_id=thread_id,
            summary=f"[{customer_name}] [DEMO DATA] Meta Ads skeleton analyzed {len(ad_sets)} mock ad sets.",
            mock=True,
        )

        return {
            "signals": data,
            "insights": insights,
            "proposals": [p.model_dump(mode="json") for p in proposals],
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

            res = self.connector.execute_action(p_dict["action_type"], p_dict.get("payload") or {})
            res_dict = {
                "success": res.success,
                "mock": True,
                "external_id": res.external_id,
                "message": res.message,
                "data": res.data,
            }
            mark_proposal_executed(
                proposal_id=pid,
                status=ProposalStatus.EXECUTED if res.success else ProposalStatus.FAILED,
                execution_result=res_dict,
                actor=p_dict.get("decided_by") or "system",
            )
            results.append({"proposal_id": pid, "final_status": ProposalStatus.EXECUTED.value, **res_dict})
        return {"execution_results": results}
