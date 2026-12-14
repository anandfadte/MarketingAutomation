"""Google Ads Agent (SKELETON — Phase 2 mock-backed interface wired into approval loop)."""

from __future__ import annotations

from typing import Any

from connectors.google_ads_mock import GoogleAdsMockConnector
from core.approval import is_client_paused, mark_proposal_executed
from core.audit_log import log_event
from core.customers import get_customer, get_customer_integrations
from core.state import AgentState, Proposal, ProposalStatus


class GoogleAdsAgent:
    """Analyzes Google Ads performance and proposes budget/bid changes through the approval gate."""

    agent_name = "google_ads_agent"

    def __init__(self, connector: GoogleAdsMockConnector | None = None) -> None:
        self.connector = connector or GoogleAdsMockConnector()

    def run_analysis(self, state: AgentState) -> dict[str, Any]:
        customer_id = int(state.get("customer_id") or 1)
        cust = get_customer(customer_id)
        customer_name = state.get("customer_name") or (cust["name"] if cust else f"Customer #{customer_id}")
        client_id = state.get("client_id") or str(customer_id)
        thread_id = state.get("thread_id") or state.get("run_id") or "google-ads-run"
        params = state.get("params") or {}

        if is_client_paused(client_id, "google_ads", customer_id=customer_id):
            msg = f"[{customer_name}] Customer or 'google_ads' channel is paused."
            return {"insights": [], "proposals": [], "digest_markdown": msg, "mock": True, "errors": [msg]}

        cfg = get_customer_integrations(customer_id)
        gads_cid = params.get("customer_id") or cfg.get("google_ads_customer_id") or "123-456-7890"
        target_cpa = float(params.get("target_cpa") or cfg.get("target_cpa") or 45.0)
        data = self.connector.fetch_data(customer_id=gads_cid)
        campaigns = data.get("campaigns", [])

        sorted_by_cpa = sorted(campaigns, key=lambda c: c.get("cpa_usd", 0), reverse=True)
        sorted_by_roas = sorted(campaigns, key=lambda c: c.get("roas", 0), reverse=True)

        proposals: list[Proposal] = []
        insights: list[dict[str, Any]] = []

        if len(sorted_by_cpa) >= 2:
            worst = sorted_by_cpa[0]
            best = sorted_by_roas[0]
            if worst["campaign_id"] != best["campaign_id"] and worst["cpa_usd"] > target_cpa:
                shift_amount = round(min(40.0, worst["daily_budget_usd"] * 0.25), 2)
                new_worst_budget = round(worst["daily_budget_usd"] - shift_amount, 2)
                new_best_budget = round(best["daily_budget_usd"] + shift_amount, 2)

                insights.append(
                    {
                        "type": "google_ads_cpa_alert",
                        "mock": True,
                        "summary": (
                            f"[DEMO DATA] Campaign '{worst['name']}' CPA is ${worst['cpa_usd']:.2f} "
                            f"(target ${target_cpa:.2f}), while '{best['name']}' achieves {best['roas']}x ROAS."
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
                        channel="google_ads",
                        action_type="budget_reallocation",
                        title=f"[DEMO DATA] Shift ${shift_amount:.0f}/day from '{worst['name']}' to '{best['name']}'",
                        summary=(
                            f"Reallocate ${shift_amount:.2f}/day from high-CPA campaign "
                            f"(${worst['cpa_usd']:.2f} CPA) to top-ROAS campaign ({best['roas']}x ROAS)."
                        ),
                        rationale=(
                            f"'{worst['name']}' exceeded target CPA (${target_cpa:.2f}) over the last 7 days "
                            f"at {worst['roas']}x ROAS. Shifting budget protects blended CPA."
                        ),
                        before_state={
                            f"{worst['name']} daily_budget_usd": worst["daily_budget_usd"],
                            f"{best['name']} daily_budget_usd": best["daily_budget_usd"],
                        },
                        after_state={
                            f"{worst['name']} daily_budget_usd": new_worst_budget,
                            f"{best['name']} daily_budget_usd": new_best_budget,
                        },
                        payload={
                            "campaign_id": worst["campaign_id"],
                            "from_campaign_id": worst["campaign_id"],
                            "to_campaign_id": best["campaign_id"],
                            "shift_usd": shift_amount,
                            "new_from_budget_usd": new_worst_budget,
                            "new_to_budget_usd": new_best_budget,
                        },
                        impact_estimate="Estimated -15% blended CPA and +6 conversions/week (demo fixture)",
                        confidence=0.82,
                        mock=True,
                    )
                )

        digest = "\n".join(
            [
                f"[DEMO DATA] Google Ads Skeleton Summary — {customer_name}",
                f"Campaigns evaluated: {len(campaigns)} | Target CPA: ${target_cpa:.2f}",
                *[i["summary"] for i in insights],
                f"Staged proposals: {len(proposals)}",
            ]
        )

        log_event(
            event_type="google_ads_demo_analysis",
            customer_id=customer_id,
            client_id=client_id,
            agent_name=self.agent_name,
            thread_id=thread_id,
            summary=f"[{customer_name}] [DEMO DATA] Google Ads skeleton analyzed {len(campaigns)} mock campaigns.",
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
