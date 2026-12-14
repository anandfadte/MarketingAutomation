"""Google Search Console & GA4 connector (Full Build — OAuth2 + live API calls)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from connectors.base import BaseConnector, ConnectorHealth
from core.config import get_settings

logger = logging.getLogger(__name__)

GSC_SCOPES = [
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/analytics.readonly",
]


class GSCGA4Connector(BaseConnector):
    """Connects to Google Search Console API and Google Analytics Data API (GA4)."""

    connector_name = "gsc_ga4"
    is_mock = False

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        site_url: str | None = None,
        ga4_property_id: str | None = None,
    ) -> None:
        settings = get_settings()
        self.client_id = client_id if client_id is not None else settings.google_client_id
        self.client_secret = client_secret if client_secret is not None else settings.google_client_secret
        self.refresh_token = refresh_token if refresh_token is not None else settings.google_refresh_token
        self.site_url = site_url if site_url is not None else settings.gsc_site_url
        self.ga4_property_id = ga4_property_id if ga4_property_id is not None else settings.ga4_property_id

    def is_configured(self) -> bool:
        return bool(
            self.client_id
            and self.client_secret
            and self.refresh_token
            and "your-google" not in self.client_id
            and (self.site_url or self.ga4_property_id)
        )

    def health_check(self) -> ConnectorHealth:
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail="OAuth2 configured for GSC/GA4" if configured else "Google OAuth2 credentials not configured",
        )

    def _build_credentials(self) -> Credentials:
        creds = Credentials(
            token=None,
            refresh_token=self.refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self.client_id,
            client_secret=self.client_secret,
            scopes=GSC_SCOPES,
        )
        creds.refresh(Request())
        return creds

    def fetch_search_analytics(
        self,
        *,
        site_url: str,
        start_date: date,
        end_date: date,
        dimensions: list[str] | None = None,
        row_limit: int = 250,
    ) -> list[dict[str, Any]]:
        """Query Google Search Console searchAnalytics.query."""
        creds = self._build_credentials()
        service = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
        body = {
            "startDate": start_date.isoformat(),
            "endDate": end_date.isoformat(),
            "dimensions": dimensions or ["query", "page"],
            "rowLimit": row_limit,
        }
        resp = service.searchanalytics().query(siteUrl=site_url, body=body).execute()
        rows = resp.get("rows", [])
        results: list[dict[str, Any]] = []
        dims = dimensions or ["query", "page"]
        for row in rows:
            keys = row.get("keys", [])
            item = {dim: keys[idx] if idx < len(keys) else "" for idx, dim in enumerate(dims)}
            item.update(
                {
                    "clicks": row.get("clicks", 0),
                    "impressions": row.get("impressions", 0),
                    "ctr": round(float(row.get("ctr", 0.0)), 4),
                    "position": round(float(row.get("position", 0.0)), 2),
                }
            )
            results.append(item)
        return results

    def fetch_sitemaps(self, *, site_url: str) -> list[dict[str, Any]]:
        """Fetch sitemap submission and error/warning counts from GSC."""
        creds = self._build_credentials()
        service = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
        resp = service.sitemaps().list(siteUrl=site_url).execute()
        sitemaps = resp.get("sitemap", [])
        return [
            {
                "path": sm.get("path"),
                "last_submitted": sm.get("lastSubmitted"),
                "is_pending": sm.get("isPending", False),
                "is_sitemaps_index": sm.get("isSitemapsIndex", False),
                "warnings": int(sm.get("warnings", 0) or 0),
                "errors": int(sm.get("errors", 0) or 0),
                "contents": sm.get("contents", []),
            }
            for sm in sitemaps
        ]

    def inspect_url(self, *, site_url: str, inspection_url: str) -> dict[str, Any]:
        """Inspect index coverage of a single URL via GSC URL Inspection API."""
        creds = self._build_credentials()
        service = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
        resp = (
            service.urlInspection()
            .index()
            .inspect(body={"inspectionUrl": inspection_url, "siteUrl": site_url})
            .execute()
        )
        index_status = resp.get("inspectionResult", {}).get("indexStatusResult", {})
        return {
            "url": inspection_url,
            "verdict": index_status.get("verdict", "UNKNOWN"),
            "coverage_state": index_status.get("coverageState", ""),
            "indexing_state": index_status.get("indexingState", ""),
            "robots_txt_state": index_status.get("robotsTxtState", ""),
            "page_fetch_state": index_status.get("pageFetchState", ""),
            "google_canonical": index_status.get("googleCanonical", ""),
            "user_canonical": index_status.get("userCanonical", ""),
            "last_crawl_time": index_status.get("lastCrawlTime", ""),
        }

    def fetch_ga4_landing_pages(self, *, property_id: str, days: int = 14) -> list[dict[str, Any]]:
        """Pull sessions, engagement rate, and conversions by landing page from GA4."""
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import DateRange, Dimension, Metric, RunReportRequest

        creds = self._build_credentials()
        client = BetaAnalyticsDataClient(credentials=creds)
        prop_name = property_id if property_id.startswith("properties/") else f"properties/{property_id}"
        request = RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="landingPagePlusQueryString")],
            metrics=[
                Metric(name="sessions"),
                Metric(name="engagementRate"),
                Metric(name="conversions"),
                Metric(name="bounceRate"),
            ],
            date_ranges=[DateRange(start_date=f"{days}daysAgo", end_date="today")],
            limit=100,
        )
        response = client.run_report(request)
        rows: list[dict[str, Any]] = []
        for row in response.rows:
            rows.append(
                {
                    "landing_page": row.dimension_values[0].value,
                    "sessions": int(float(row.metric_values[0].value or 0)),
                    "engagement_rate": round(float(row.metric_values[1].value or 0.0), 4),
                    "conversions": float(row.metric_values[2].value or 0.0),
                    "bounce_rate": round(float(row.metric_values[3].value or 0.0), 4),
                }
            )
        return rows

    def fetch_data(
        self,
        *,
        site_url: str | None = None,
        ga4_property_id: str | None = None,
        inspect_urls: list[str] | None = None,
        lookback_days: int = 7,
    ) -> dict[str, Any]:
        """Pull current vs prior-period GSC analytics, sitemaps, URL inspection, and GA4 landing pages."""
        target_site = site_url or self.site_url
        target_ga4 = ga4_property_id or self.ga4_property_id

        if not self.is_configured():
            return {
                "configured": False,
                "mock": False,
                "site_url": target_site,
                "error": "GSC/GA4 OAuth2 credentials not configured in .env.",
                "current_queries": [],
                "previous_queries": [],
                "decay_baseline_queries": [],
                "sitemaps": [],
                "url_inspections": [],
                "ga4_landing_pages": [],
            }

        today = date.today()
        # GSC data typically lags ~2 days
        end_cur = today - timedelta(days=2)
        start_cur = end_cur - timedelta(days=lookback_days - 1)
        end_prev = start_cur - timedelta(days=1)
        start_prev = end_prev - timedelta(days=lookback_days - 1)
        end_baseline = end_prev - timedelta(days=14)
        start_baseline = end_baseline - timedelta(days=13)

        errors: list[str] = []
        current_queries: list[dict[str, Any]] = []
        previous_queries: list[dict[str, Any]] = []
        decay_baseline_queries: list[dict[str, Any]] = []
        sitemaps: list[dict[str, Any]] = []
        inspections: list[dict[str, Any]] = []
        ga4_pages: list[dict[str, Any]] = []

        if target_site:
            try:
                current_queries = self.fetch_search_analytics(
                    site_url=target_site, start_date=start_cur, end_date=end_cur
                )
                previous_queries = self.fetch_search_analytics(
                    site_url=target_site, start_date=start_prev, end_date=end_prev
                )
                decay_baseline_queries = self.fetch_search_analytics(
                    site_url=target_site, start_date=start_baseline, end_date=end_baseline, dimensions=["page"]
                )
            except Exception as exc:
                logger.warning("GSC search analytics error: %s", exc)
                errors.append(f"GSC search analytics failed: {exc}")

            try:
                sitemaps = self.fetch_sitemaps(site_url=target_site)
            except Exception as exc:
                logger.warning("GSC sitemaps error: %s", exc)
                errors.append(f"GSC sitemaps failed: {exc}")

            urls_to_check = inspect_urls or list({r["page"] for r in current_queries[:5] if r.get("page")})
            for u in urls_to_check[:5]:
                try:
                    inspections.append(self.inspect_url(site_url=target_site, inspection_url=u))
                except Exception as exc:
                    errors.append(f"URL inspection failed for {u}: {exc}")

        if target_ga4:
            try:
                ga4_pages = self.fetch_ga4_landing_pages(property_id=target_ga4, days=lookback_days * 2)
            except Exception as exc:
                logger.warning("GA4 Data API error: %s", exc)
                errors.append(f"GA4 query failed: {exc}")

        return {
            "configured": True,
            "mock": False,
            "site_url": target_site,
            "ga4_property_id": target_ga4,
            "period": {
                "current": [start_cur.isoformat(), end_cur.isoformat()],
                "previous": [start_prev.isoformat(), end_prev.isoformat()],
            },
            "current_queries": current_queries,
            "previous_queries": previous_queries,
            "decay_baseline_queries": decay_baseline_queries,
            "sitemaps": sitemaps,
            "url_inspections": inspections,
            "ga4_landing_pages": ga4_pages,
            "errors": errors,
        }
