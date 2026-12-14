"""Google PageSpeed Insights API connector for Core Web Vitals (Full Build)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from connectors.base import BaseConnector, ConnectorHealth
from core.config import get_settings

logger = logging.getLogger(__name__)

PSI_ENDPOINT = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"


class PageSpeedConnector(BaseConnector):
    """Fetches Core Web Vitals (LCP, INP, CLS) and Lighthouse performance score."""

    connector_name = "pagespeed"
    is_mock = False

    def __init__(self, api_key: str | None = None) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.pagespeed_api_key

    def is_configured(self) -> bool:
        # PageSpeed API works even without an API key (rate-limited), or with PAGESPEED_API_KEY
        return bool(self.api_key and "your-google" not in self.api_key)

    def health_check(self) -> ConnectorHealth:
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=True,
            detail="API key configured" if configured else "Unauthenticated mode (set PAGESPEED_API_KEY for higher quota)",
        )

    def analyze_url(self, url: str, strategy: str = "mobile") -> dict[str, Any]:
        """Run PageSpeed Insights for a single URL and extract CWV metrics."""
        params: dict[str, Any] = {
            "url": url,
            "strategy": strategy,
            "category": "performance",
        }
        if self.is_configured():
            params["key"] = self.api_key

        with httpx.Client(timeout=45.0) as client:
            resp = client.get(PSI_ENDPOINT, params=params)
            resp.raise_for_status()
            data = resp.json()

        lighthouse = data.get("lighthouseResult", {})
        audits = lighthouse.get("audits", {})
        perf_score = lighthouse.get("categories", {}).get("performance", {}).get("score")

        # LCP in seconds, INP in ms, CLS unitless
        lcp_ms = audits.get("largest-contentful-paint", {}).get("numericValue")
        cls_val = audits.get("cumulative-layout-shift", {}).get("numericValue")
        inp_ms = (
            audits.get("interaction-to-next-paint", {}).get("numericValue")
            or audits.get("max-potential-fid", {}).get("numericValue")
        )
        fcp_ms = audits.get("first-contentful-paint", {}).get("numericValue")
        ttfb_ms = audits.get("server-response-time", {}).get("numericValue")

        # Also check field data (CrUX) if available
        field_metrics = data.get("loadingExperience", {}).get("metrics", {})
        if inp_ms is None and "INTERACTION_TO_NEXT_PAINT" in field_metrics:
            inp_ms = field_metrics["INTERACTION_TO_NEXT_PAINT"].get("percentile")

        return {
            "url": url,
            "strategy": strategy,
            "performance_score": round(float(perf_score) * 100, 1) if perf_score is not None else None,
            "lcp_seconds": round(float(lcp_ms) / 1000.0, 2) if lcp_ms is not None else None,
            "inp_ms": round(float(inp_ms), 1) if inp_ms is not None else None,
            "cls": round(float(cls_val), 3) if cls_val is not None else None,
            "fcp_seconds": round(float(fcp_ms) / 1000.0, 2) if fcp_ms is not None else None,
            "ttfb_ms": round(float(ttfb_ms), 1) if ttfb_ms is not None else None,
            "mock": False,
        }

    def fetch_data(self, *, urls: list[str] | None = None, strategy: str = "mobile") -> dict[str, Any]:
        """Analyze one or more URLs via PageSpeed Insights API."""
        target_urls = urls or []
        results: list[dict[str, Any]] = []
        errors: list[str] = []

        for u in target_urls:
            try:
                results.append(self.analyze_url(u, strategy=strategy))
            except Exception as exc:
                logger.warning("PageSpeed API error for %s: %s", u, exc)
                errors.append(f"{u}: {exc}")

        return {
            "configured": True,
            "mock": False,
            "strategy": strategy,
            "results": results,
            "errors": errors,
        }
