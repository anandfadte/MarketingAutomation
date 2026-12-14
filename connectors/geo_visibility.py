"""GEO / AI-Visibility connector (SKELETON — swap for Profound/Otterly.ai API when ready)."""

from __future__ import annotations

from typing import Any

from connectors.base import BaseConnector, ConnectorHealth
from core.config import get_settings


class GeoVisibilityConnector(BaseConnector):
    """Mock AI-visibility connector representing GEO tracking across ChatGPT, Perplexity, Gemini."""

    connector_name = "geo_visibility"
    is_mock = True

    def is_configured(self) -> bool:
        settings = get_settings()
        return bool(settings.geo_live and settings.geo_provider_api_key)

    def health_check(self) -> ConnectorHealth:
        return ConnectorHealth(
            connector=self.connector_name,
            configured=self.is_configured(),
            mock=True,
            healthy=True,
            detail="AI visibility tracking not yet connected to a live provider (mock fixture active)",
        )

    def fetch_data(self, *, site_url: str = "", brand_name: str = "Client Brand", **kwargs: Any) -> dict[str, Any]:
        """Return mock AI-visibility placeholder metrics tagged with mock=True."""
        return {
            "mock": True,
            "connected": False,
            "provider": "placeholder (Profound / Otterly.ai slot)",
            "status_note": "AI visibility tracking not yet connected to a live provider.",
            "site_url": site_url,
            "brand_name": brand_name,
            "engines": [
                {
                    "engine": "ChatGPT Search",
                    "brand_mention_rate": 0.18,
                    "citation_share": 0.11,
                    "tracked_prompts": 25,
                    "mock": True,
                },
                {
                    "engine": "Perplexity",
                    "brand_mention_rate": 0.24,
                    "citation_share": 0.15,
                    "tracked_prompts": 25,
                    "mock": True,
                },
                {
                    "engine": "Google AI Overviews",
                    "brand_mention_rate": 0.21,
                    "citation_share": 0.14,
                    "tracked_prompts": 25,
                    "mock": True,
                },
            ],
            "llms_txt_detected": None,
        }
