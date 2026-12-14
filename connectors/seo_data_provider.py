"""Semrush / Ahrefs SEO data provider wrapper (Full Build behind SEO_PROVIDER_ENABLED flag)."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from connectors.base import BaseConnector, ConnectorHealth
from core.config import get_settings

logger = logging.getLogger(__name__)


class SEODataProviderConnector(BaseConnector):
    """Wraps Semrush or Ahrefs REST APIs for rank tracking, competitor gap, and backlinks.

    Gracefully degrades (returns available=False) when SEO_PROVIDER_ENABLED is False
    or no API key is set.
    """

    connector_name = "seo_data_provider"
    is_mock = False

    def __init__(
        self,
        enabled: bool | None = None,
        provider: str | None = None,
        semrush_api_key: str | None = None,
        ahrefs_api_key: str | None = None,
    ) -> None:
        settings = get_settings()
        try:
            from core.agency_config import get_agency_config
            db_semrush = get_agency_config("semrush_api_key")
            db_ahrefs  = get_agency_config("ahrefs_api_key")
            db_provider = get_agency_config("seo_provider")
        except Exception:
            db_semrush = db_ahrefs = db_provider = ""
        self.enabled = enabled if enabled is not None else settings.seo_provider_enabled
        self.provider = (provider or db_provider or settings.seo_provider).lower()
        self.semrush_api_key = semrush_api_key if semrush_api_key is not None else (db_semrush or settings.semrush_api_key)
        self.ahrefs_api_key  = ahrefs_api_key  if ahrefs_api_key  is not None else (db_ahrefs  or settings.ahrefs_api_key)
        # If keys are set in DB, treat the provider as enabled even if the .env flag is off
        if not self.enabled and (self.semrush_api_key or self.ahrefs_api_key):
            self.enabled = True

    def _active_key(self) -> str:
        return self.semrush_api_key if self.provider == "semrush" else self.ahrefs_api_key

    def is_configured(self) -> bool:
        key = self._active_key()
        return bool(self.enabled and key and "your-" not in key)

    def health_check(self) -> ConnectorHealth:
        if not self.enabled:
            return ConnectorHealth(
                connector=self.connector_name,
                configured=False,
                mock=False,
                healthy=True,
                detail="Disabled via SEO_PROVIDER_ENABLED=false (degrades gracefully)",
            )
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail=f"{self.provider} configured" if configured else f"{self.provider} API key missing",
        )

    @staticmethod
    def _extract_domain(site_url: str) -> str:
        parsed = urlparse(site_url if "://" in site_url else f"https://{site_url}")
        return parsed.netloc.lower().lstrip("www.")

    def _semrush_domain_organic(self, domain: str, limit: int = 50) -> list[dict[str, Any]]:
        params = {
            "type": "domain_organic",
            "key": self.semrush_api_key,
            "display_limit": limit,
            "export_columns": "Ph,Po,Nq,Cp,Ur,Tr",
            "domain": domain,
            "database": "us",
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.get("https://api.semrush.com/", params=params)
            resp.raise_for_status()
            lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
        if len(lines) <= 1:
            return []
        headers = lines[0].split(";")
        rows: list[dict[str, Any]] = []
        for line in lines[1:]:
            parts = line.split(";")
            rec = dict(zip(headers, parts))
            rows.append(
                {
                    "keyword": rec.get("Keyword", rec.get("Ph", "")),
                    "position": int(float(rec.get("Position", rec.get("Po", 0) or 0))),
                    "volume": int(float(rec.get("Search Volume", rec.get("Nq", 0) or 0))),
                    "cpc": float(rec.get("CPC", rec.get("Cp", 0) or 0)),
                    "url": rec.get("Url", rec.get("Ur", "")),
                }
            )
        return rows

    def _semrush_backlinks_overview(self, domain: str) -> dict[str, Any]:
        params = {
            "type": "backlinks_overview",
            "key": self.semrush_api_key,
            "target": domain,
            "target_type": "root_domain",
            "export_columns": "total,domains_num,urls_num,follows_num,nofollows_num",
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.get("https://api.semrush.com/analytics/v1/", params=params)
            resp.raise_for_status()
            lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
        if len(lines) <= 1:
            return {}
        headers = lines[0].split(";")
        parts = lines[1].split(";")
        return dict(zip(headers, parts))

    def _ahrefs_domain_keywords(self, domain: str, limit: int = 50) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.ahrefs_api_key}"}
        params = {
            "target": domain,
            "mode": "subdomains",
            "limit": limit,
            "select": "keyword,best_position,volume,cpc,best_position_url",
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.get("https://api.ahrefs.com/v3/site-explorer/organic-keywords", headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
        return [
            {
                "keyword": kw.get("keyword", ""),
                "position": kw.get("best_position", 0),
                "volume": kw.get("volume", 0),
                "cpc": kw.get("cpc", 0),
                "url": kw.get("best_position_url", ""),
            }
            for kw in data.get("keywords", [])
        ]

    def _ahrefs_backlinks_stats(self, domain: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.ahrefs_api_key}"}
        params = {"target": domain, "mode": "subdomains"}
        with httpx.Client(timeout=20.0) as client:
            resp = client.get("https://api.ahrefs.com/v3/site-explorer/backlinks-stats", headers=headers, params=params)
            resp.raise_for_status()
            return resp.json()

    def _semrush_domain_overview(self, domain: str) -> dict[str, Any]:
        """Fetch domain overview (organic traffic estimate, AS score, keywords count)."""
        params = {
            "type": "domain_ranks",
            "key": self.semrush_api_key,
            "export_columns": "Dn,Rk,Or,Ot,Oc,Ad,At,Ac",
            "domain": domain,
            "database": "us",
        }
        with httpx.Client(timeout=15.0) as client:
            resp = client.get("https://api.semrush.com/", params=params)
            resp.raise_for_status()
            lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
        if len(lines) <= 1:
            return {}
        headers = lines[0].split(";")
        parts = lines[1].split(";")
        raw = dict(zip(headers, parts))
        return {
            "authority_score": int(float(raw.get("Rk", 0) or 0)),
            "organic_keywords": int(float(raw.get("Or", 0) or 0)),
            "organic_traffic": int(float(raw.get("Ot", 0) or 0)),
            "paid_keywords": int(float(raw.get("Ad", 0) or 0)),
        }

    def _ahrefs_domain_overview(self, domain: str) -> dict[str, Any]:
        """Fetch Ahrefs domain rating and organic traffic estimate."""
        headers = {"Authorization": f"Bearer {self.ahrefs_api_key}"}
        params = {"target": domain, "mode": "subdomains", "select": "domain_rating,org_keywords,org_traffic,backlinks"}
        with httpx.Client(timeout=15.0) as client:
            resp = client.get("https://api.ahrefs.com/v3/site-explorer/domain-rating", headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
        dr = data.get("domain", {}) or data
        return {
            "domain_rating": float(dr.get("domain_rating", 0) or 0),
            "organic_keywords": int(dr.get("org_keywords", 0) or 0),
            "organic_traffic": int(dr.get("org_traffic", 0) or 0),
            "backlinks": int(dr.get("backlinks", 0) or 0),
        }

    def fetch_domain_overview(self, *, site_url: str) -> dict[str, Any]:
        """Return a lightweight domain-level summary for the insights dashboard."""
        if not self.is_configured():
            return {"available": False, "provider": self.provider, "reason": "SEO provider not configured"}
        domain = self._extract_domain(site_url)
        try:
            if self.provider == "semrush":
                overview = self._semrush_domain_overview(domain)
            else:
                overview = self._ahrefs_domain_overview(domain)
            return {"available": True, "provider": self.provider, "domain": domain, **overview}
        except Exception as exc:
            logger.warning("Domain overview error (%s): %s", self.provider, exc)
            return {"available": False, "provider": self.provider, "error": str(exc)}

    def fetch_data(
        self,
        *,
        site_url: str,
        competitors: list[str] | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Pull rank tracking, competitor keyword gap, and backlinks if enabled."""
        if not self.is_configured():
            reason = (
                "SEO_PROVIDER_ENABLED is false"
                if not self.enabled
                else f"{self.provider} API key not configured"
            )
            return {
                "available": False,
                "provider": self.provider,
                "reason": f"Skipped competitive SEO analysis ({reason}).",
                "own_keywords": [],
                "keyword_gaps": [],
                "backlinks": {},
                "mock": False,
            }

        domain = self._extract_domain(site_url)
        comp_domains = [self._extract_domain(c) for c in (competitors or get_settings().competitor_domain_list)]
        errors: list[str] = []

        own_keywords: list[dict[str, Any]] = []
        comp_keywords: list[dict[str, Any]] = []
        backlinks: dict[str, Any] = {}

        try:
            if self.provider == "semrush":
                own_keywords = self._semrush_domain_organic(domain, limit=limit)
                backlinks = self._semrush_backlinks_overview(domain)
                for comp in comp_domains[:3]:
                    for kw in self._semrush_domain_organic(comp, limit=limit):
                        kw["competitor_domain"] = comp
                        comp_keywords.append(kw)
            else:
                own_keywords = self._ahrefs_domain_keywords(domain, limit=limit)
                backlinks = self._ahrefs_backlinks_stats(domain)
                for comp in comp_domains[:3]:
                    for kw in self._ahrefs_domain_keywords(comp, limit=limit):
                        kw["competitor_domain"] = comp
                        comp_keywords.append(kw)
        except Exception as exc:
            logger.warning("SEO provider (%s) error: %s", self.provider, exc)
            errors.append(str(exc))

        own_set = {k["keyword"].lower() for k in own_keywords if k.get("keyword")}
        gaps = [k for k in comp_keywords if k.get("keyword", "").lower() not in own_set]
        gaps.sort(key=lambda x: x.get("volume", 0), reverse=True)

        return {
            "available": True,
            "provider": self.provider,
            "domain": domain,
            "own_keywords": own_keywords,
            "keyword_gaps": gaps[:25],
            "backlinks": backlinks,
            "errors": errors,
            "mock": False,
        }
