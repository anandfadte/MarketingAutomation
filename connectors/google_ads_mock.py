"""Google Ads mock connector (SKELETON — Phase 2 fixture data shaped like Google Ads API)."""

from __future__ import annotations

from typing import Any

from connectors.base import BaseConnector, ConnectorHealth, WriteResult


class GoogleAdsMockConnector(BaseConnector):
    """Returns realistic Google Ads campaign fixtures shaped like the real Google Ads API client."""

    connector_name = "google_ads_mock"
    is_mock = True

    def is_configured(self) -> bool:
        return False  # Intentionally mocked in Phase 1 build

    def health_check(self) -> ConnectorHealth:
        return ConnectorHealth(
            connector=self.connector_name,
            configured=False,
            mock=True,
            healthy=True,
            detail="DEMO DATA mode — mocked Google Ads API fixtures (GOOGLE_ADS_LIVE=false)",
        )

    def fetch_data(self, *, customer_id: str = "123-456-7890", **kwargs: Any) -> dict[str, Any]:
        """Return fixture campaigns shaped like GAQL Campaign/Metrics responses, all tagged mock=True."""
        campaigns = [
            {
                "resource_name": f"customers/{customer_id}/campaigns/1001",
                "campaign_id": "1001",
                "name": "Search - High Intent Brand & Core",
                "status": "ENABLED",
                "advertising_channel_type": "SEARCH",
                "daily_budget_usd": 120.0,
                "impressions": 14200,
                "clicks": 1136,
                "ctr": 0.08,
                "average_cpc_usd": 1.38,
                "cost_usd": 1567.68,
                "conversions": 64.0,
                "cpa_usd": 24.50,
                "roas": 4.6,
                "mock": True,
            },
            {
                "resource_name": f"customers/{customer_id}/campaigns/1002",
                "campaign_id": "1002",
                "name": "Search - Generic Category Broad",
                "status": "ENABLED",
                "advertising_channel_type": "SEARCH",
                "daily_budget_usd": 150.0,
                "impressions": 29800,
                "clicks": 894,
                "ctr": 0.03,
                "average_cpc_usd": 2.45,
                "cost_usd": 2190.30,
                "conversions": 18.0,
                "cpa_usd": 121.68,
                "roas": 1.1,
                "mock": True,
            },
            {
                "resource_name": f"customers/{customer_id}/campaigns/1003",
                "campaign_id": "1003",
                "name": "Search - Competitor Conquesting",
                "status": "ENABLED",
                "advertising_channel_type": "SEARCH",
                "daily_budget_usd": 80.0,
                "impressions": 9400,
                "clicks": 376,
                "ctr": 0.04,
                "average_cpc_usd": 2.10,
                "cost_usd": 789.60,
                "conversions": 15.0,
                "cpa_usd": 52.64,
                "roas": 2.4,
                "mock": True,
            },
        ]
        return {
            "mock": True,
            "label": "DEMO DATA",
            "customer_id": customer_id,
            "date_range": "LAST_7_DAYS",
            "campaigns": campaigns,
        }

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Simulate executing an approved Google Ads budget/bid mutation in demo mode."""
        return WriteResult(
            success=True,
            connector=self.connector_name,
            action_type=action_type,
            mock=True,
            manual_required=False,
            external_id=f"mock-gads-op-{payload.get('campaign_id', '0000')}",
            message=f"[DEMO DATA] Simulated Google Ads '{action_type}' execution on mock campaign fixture.",
            data={"mock": True, "applied_payload": payload},
        )
