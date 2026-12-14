"""Meta Marketing API mock connector (SKELETON — Phase 3 fixture data shaped like Graph API Insights)."""

from __future__ import annotations

from typing import Any

from connectors.base import BaseConnector, ConnectorHealth, WriteResult


class MetaMarketingMockConnector(BaseConnector):
    """Returns realistic Meta Ads campaign/adset fixtures shaped like Meta Graph API responses."""

    connector_name = "meta_marketing_mock"
    is_mock = True

    def is_configured(self) -> bool:
        return False  # Intentionally mocked until Meta App Review clears

    def health_check(self) -> ConnectorHealth:
        return ConnectorHealth(
            connector=self.connector_name,
            configured=False,
            mock=True,
            healthy=True,
            detail="DEMO DATA mode — mocked Meta Marketing Graph API fixtures (META_ADS_LIVE=false)",
        )

    def fetch_data(self, *, ad_account_id: str = "act_987654321", **kwargs: Any) -> dict[str, Any]:
        """Return fixture ad sets shaped like Meta Graph API Insights, all tagged mock=True."""
        ad_sets = [
            {
                "adset_id": "23851001",
                "campaign_name": "Conversions - Retargeting 30d",
                "adset_name": "Site Visitors + Cart Abandoners",
                "status": "ACTIVE",
                "daily_budget_usd": 65.0,
                "impressions": 24500,
                "reach": 11200,
                "frequency": 2.19,
                "clicks": 735,
                "ctr": 0.03,
                "cpc_usd": 0.62,
                "spend_usd": 455.70,
                "purchases": 29,
                "cpa_usd": 15.71,
                "roas": 5.2,
                "mock": True,
            },
            {
                "adset_id": "23851002",
                "campaign_name": "Prospecting - Broad Lookalike 2%",
                "adset_name": "UGC Video Hook A (Fatigued)",
                "status": "ACTIVE",
                "daily_budget_usd": 110.0,
                "impressions": 68000,
                "reach": 19500,
                "frequency": 3.49,
                "clicks": 544,
                "ctr": 0.008,
                "cpc_usd": 1.41,
                "spend_usd": 767.04,
                "purchases": 7,
                "cpa_usd": 109.58,
                "roas": 0.9,
                "mock": True,
            },
        ]
        return {
            "mock": True,
            "label": "DEMO DATA",
            "ad_account_id": ad_account_id,
            "date_preset": "last_7d",
            "ad_sets": ad_sets,
        }

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Simulate executing an approved Meta Ads budget/status mutation in demo mode."""
        return WriteResult(
            success=True,
            connector=self.connector_name,
            action_type=action_type,
            mock=True,
            manual_required=False,
            external_id=f"mock-meta-op-{payload.get('adset_id', '0000')}",
            message=f"[DEMO DATA] Simulated Meta Ads '{action_type}' execution on mock ad set fixture.",
            data={"mock": True, "applied_payload": payload},
        )
