"""HubSpot CRM connector — read-only deal and contact summary for the dashboard CRM card."""

from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)

_BASE = "https://api.hubapi.com"
_TIMEOUT = 10


class HubSpotConnector:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key.strip()
        self.enabled = bool(self.api_key)
        self._headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _get(self, path: str, params: dict | None = None) -> dict:
        resp = requests.get(f"{_BASE}{path}", headers=self._headers, params=params or {}, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def get_deals_summary(self) -> dict[str, Any]:
        """Return open deal count and total pipeline value."""
        try:
            data = self._get(
                "/crm/v3/objects/deals",
                params={
                    "limit": 100,
                    "properties": "amount,dealstage,closedate,dealname",
                    "filterGroups": "",
                },
            )
            deals = data.get("results", [])
            # Count only non-closed deals (exclude closedwon / closedlost stages)
            closed_stages = {"closedwon", "closedlost"}
            open_deals = [
                d for d in deals
                if d.get("properties", {}).get("dealstage", "") not in closed_stages
            ]
            pipeline_value = sum(
                float(d.get("properties", {}).get("amount") or 0)
                for d in open_deals
            )
            won_deals = [d for d in deals if d.get("properties", {}).get("dealstage") == "closedwon"]
            won_value = sum(float(d.get("properties", {}).get("amount") or 0) for d in won_deals)
            return {
                "open_deal_count": len(open_deals),
                "pipeline_value": round(pipeline_value, 2),
                "won_deal_count": len(won_deals),
                "won_value": round(won_value, 2),
                "total_fetched": len(deals),
            }
        except Exception as exc:
            logger.warning("HubSpot deals fetch failed: %s", exc)
            return {"open_deal_count": None, "pipeline_value": None, "error": str(exc)}

    def get_contacts_summary(self) -> dict[str, Any]:
        """Return total contact count and recently created contacts."""
        try:
            data = self._get("/crm/v3/objects/contacts", params={"limit": 1})
            total = data.get("total", 0)
            return {"total_contacts": total}
        except Exception as exc:
            logger.warning("HubSpot contacts fetch failed: %s", exc)
            return {"total_contacts": None, "error": str(exc)}

    def get_snapshot(self) -> dict[str, Any]:
        """Combined CRM snapshot for the dashboard card."""
        if not self.enabled:
            return {"configured": False}
        deals = self.get_deals_summary()
        contacts = self.get_contacts_summary()
        return {
            "configured": True,
            "open_deal_count": deals.get("open_deal_count"),
            "pipeline_value": deals.get("pipeline_value"),
            "won_deal_count": deals.get("won_deal_count"),
            "won_value": deals.get("won_value"),
            "total_contacts": contacts.get("total_contacts"),
            "error": deals.get("error") or contacts.get("error"),
        }
