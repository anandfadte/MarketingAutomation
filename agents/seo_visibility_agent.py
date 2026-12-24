"""Unified SEO & Visibility Agent (Phase 1 Full Build).

Covers classic SEO (technical health, ranking movements, competitor keyword gap,
content decay, internal linking, crawl hygiene, on-page title/meta rewrites),
reputation & reviews (Google Business Profile, Trustpilot), and the GEO / AI
visibility placeholder slot — all routed through the shared human approval gate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import desc, select

from connectors.geo_visibility import GeoVisibilityConnector
from connectors.google_business_profile import GoogleBusinessProfileConnector
from connectors.gsc_ga4 import GSCGA4Connector
from connectors.pagespeed import PageSpeedConnector
from connectors.seo_data_provider import SEODataProviderConnector
from connectors.trustpilot import TrustpilotConnector
from connectors.wordpress_cms import WordPressCMSConnector
from core.ai_visibility import summary as visibility_summary
from core.brand import brand_prompt
from core.approval import already_drafted, is_client_paused, mark_proposal_executed
from core.audit_log import log_event
from core.config import get_settings
from core.customers import build_customer_connectors, get_customer
from core.llm import generate_structured_text
from core.state import AgentState, Proposal, ProposalStatus
from db.database import get_db
from db.models import MetricSnapshot

logger = logging.getLogger(__name__)


def _extract_json_ld_types(soup: BeautifulSoup) -> list[str]:
    """Extract schema.org @type values from all <script type='application/ld+json'> blocks."""
    found: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _collect(item)
        elif isinstance(node, dict):
            raw_type = node.get("@type")
            if isinstance(raw_type, str) and raw_type.strip():
                found.append(raw_type.strip())
            elif isinstance(raw_type, list):
                for t in raw_type:
                    if isinstance(t, str) and t.strip():
                        found.append(t.strip())
            if "@graph" in node:
                _collect(node["@graph"])

    for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
            _collect(parsed)
        except Exception:
            continue

    return list(dict.fromkeys(found))


class SEOSiteCrawler:
    """Lightweight site crawler for current meta tags, redirect chains, duplicates, orphans, and link graph."""

    def __init__(self, max_pages: int = 15, timeout: float = 10.0) -> None:
        self.max_pages = max_pages
        self.timeout = timeout

    def crawl(self, seed_urls: list[str]) -> dict[str, Any]:
        if not seed_urls:
            return {"pages": {}, "redirect_chains": [], "duplicates": [], "orphan_pages": [], "errors": []}

        parsed_root = urlparse(seed_urls[0] if "://" in seed_urls[0] else f"https://{seed_urls[0]}")
        root_host = parsed_root.netloc.lower()
        queue: list[str] = [u if "://" in u else f"https://{u}" for u in seed_urls]
        visited: set[str] = set()
        pages: dict[str, dict[str, Any]] = {}
        redirect_chains: list[dict[str, Any]] = []
        inbound_links: dict[str, set[str]] = {}
        errors: list[str] = []

        with httpx.Client(timeout=self.timeout, follow_redirects=True, headers={"User-Agent": "MarketingMVP-SEOBot/1.0"}) as client:
            while queue and len(visited) < self.max_pages:
                url = queue.pop(0)
                if url in visited:
                    continue
                visited.add(url)
                try:
                    resp = client.get(url)
                    if len(resp.history) > 1:
                        redirect_chains.append(
                            {
                                "start_url": url,
                                "hops": len(resp.history),
                                "chain": [str(r.url) for r in resp.history] + [str(resp.url)],
                            }
                        )
                    content_type = resp.headers.get("content-type", "")
                    if "text/html" not in content_type:
                        continue

                    soup = BeautifulSoup(resp.text, "lxml")
                    title_tag = soup.title.string.strip() if soup.title and soup.title.string else ""
                    meta_desc_el = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
                    meta_desc = (meta_desc_el.get("content") or "").strip() if meta_desc_el else ""
                    h1_el = soup.find("h1")
                    h1_text = h1_el.get_text(" ", strip=True) if h1_el else ""
                    body_text = soup.get_text(" ", strip=True)[:4000]
                    content_hash = hashlib.md5(body_text.encode("utf-8", errors="ignore")).hexdigest()

                    out_links: list[str] = []
                    for a in soup.find_all("a", href=True):
                        href = urljoin(str(resp.url), a["href"]).split("#")[0]
                        p_href = urlparse(href)
                        if p_href.scheme in {"http", "https"} and p_href.netloc.lower() == root_host:
                            out_links.append(href)
                            inbound_links.setdefault(href, set()).add(url)
                            if href not in visited and href not in queue and len(visited) + len(queue) < self.max_pages * 2:
                                queue.append(href)

                    pages[url] = {
                        "url": url,
                        "final_url": str(resp.url),
                        "status_code": resp.status_code,
                        "title": title_tag,
                        "meta_description": meta_desc,
                        "h1": h1_text,
                        "text_snippet": body_text[:600],
                        "content_hash": content_hash,
                        "json_ld_types": _extract_json_ld_types(soup),
                        "outbound_links": list(dict.fromkeys(out_links)),
                    }
                except Exception as exc:
                    errors.append(f"Crawl failed for {url}: {exc}")

        # Duplicate title / meta / content checks
        duplicates: list[dict[str, Any]] = []
        by_title: dict[str, list[str]] = {}
        by_hash: dict[str, list[str]] = {}
        for u, info in pages.items():
            if info["title"]:
                by_title.setdefault(info["title"].lower(), []).append(u)
            by_hash.setdefault(info["content_hash"], []).append(u)

        for title_key, urls in by_title.items():
            if len(urls) > 1:
                duplicates.append({"type": "duplicate_title", "value": title_key, "urls": urls})
        for h_key, urls in by_hash.items():
            if len(urls) > 1:
                duplicates.append({"type": "duplicate_content", "hash": h_key, "urls": urls})

        # Orphan pages among crawled non-root URLs
        orphan_pages: list[str] = []
        root_url = queue[0] if queue else (seed_urls[0] if seed_urls else "")
        for u in pages:
            if u.rstrip("/") == root_url.rstrip("/"):
                continue
            if len(inbound_links.get(u, set())) == 0:
                orphan_pages.append(u)

        return {
            "pages": pages,
            "inbound_links": {k: list(v) for k, v in inbound_links.items()},
            "redirect_chains": redirect_chains,
            "duplicates": duplicates,
            "orphan_pages": orphan_pages,
            "errors": errors,
        }


class SEOVisibilityAgent:
    """Unified Phase 1 SEO, Reputation, and GEO agent."""

    agent_name = "seo_visibility_agent"

    def __init__(
        self,
        gsc_ga4: GSCGA4Connector | None = None,
        pagespeed: PageSpeedConnector | None = None,
        seo_provider: SEODataProviderConnector | None = None,
        wordpress: WordPressCMSConnector | None = None,
        gbp: GoogleBusinessProfileConnector | None = None,
        trustpilot: TrustpilotConnector | None = None,
        geo: GeoVisibilityConnector | None = None,
        crawler: SEOSiteCrawler | None = None,
    ) -> None:
        self.gsc_ga4 = gsc_ga4 or GSCGA4Connector()
        self.pagespeed = pagespeed or PageSpeedConnector()
        self.seo_provider = seo_provider or SEODataProviderConnector()
        self.wordpress = wordpress or WordPressCMSConnector()
        self.gbp = gbp or GoogleBusinessProfileConnector()
        self.trustpilot = trustpilot or TrustpilotConnector()
        self.geo = geo or GeoVisibilityConnector()
        self.crawler = crawler or SEOSiteCrawler()

    # ------------------------------------------------------------------
    # Snapshot persistence for time-series regressions & ranking deltas
    # ------------------------------------------------------------------
    @staticmethod
    def _get_previous_snapshot(
        client_id: str,
        source: str,
        dimension_key: str,
        *,
        customer_id: int = 1,
    ) -> dict[str, Any] | None:
        with get_db() as db:
            stmt = (
                select(MetricSnapshot)
                .where(
                    MetricSnapshot.customer_id == customer_id,
                    MetricSnapshot.source == source,
                    MetricSnapshot.dimension_key == dimension_key,
                )
                .order_by(desc(MetricSnapshot.captured_at))
                .limit(1)
            )
            row = db.scalars(stmt).first()
            return dict(row.metrics) if row and row.metrics else None

    @staticmethod
    def _save_snapshot(
        client_id: str,
        source: str,
        dimension_key: str,
        metrics: dict[str, Any],
        *,
        customer_id: int = 1,
    ) -> None:
        with get_db() as db:
            db.add(
                MetricSnapshot(
                    customer_id=customer_id,
                    client_id=client_id,
                    source=source,
                    dimension_key=dimension_key,
                    metrics=metrics,
                )
            )

    # ------------------------------------------------------------------
    # Analytical detectors
    # ------------------------------------------------------------------
    def analyze_technical_health(
        self,
        *,
        client_id: str,
        psi_data: dict[str, Any],
        gsc_data: dict[str, Any],
        customer_id: int = 1,
    ) -> list[dict[str, Any]]:
        """Detect Core Web Vitals regressions/failures, sitemap errors, and GSC index issues."""
        issues: list[dict[str, Any]] = []

        for item in psi_data.get("results", []):
            url = item["url"]
            prev = self._get_previous_snapshot(client_id, "pagespeed", url, customer_id=customer_id)
            lcp = item.get("lcp_seconds")
            inp = item.get("inp_ms")
            cls = item.get("cls")

            if prev and lcp is not None and prev.get("lcp_seconds") is not None:
                prev_lcp = float(prev["lcp_seconds"])
                if lcp - prev_lcp >= 0.8 and lcp > 2.5:
                    issues.append(
                        {
                            "category": "technical_cwv_regression",
                            "severity": "high",
                            "url": url,
                            "summary": f"LCP on {url} jumped from {prev_lcp:.1f}s to {lcp:.1f}s (threshold 2.5s).",
                            "metrics": item,
                        }
                    )
            if lcp is not None and lcp > 2.5:
                issues.append(
                    {
                        "category": "technical_cwv_lcp",
                        "severity": "high" if lcp > 4.0 else "medium",
                        "url": url,
                        "summary": f"Poor LCP on {url}: {lcp:.2f}s (target <= 2.5s).",
                        "metrics": item,
                    }
                )
            if inp is not None and inp > 200:
                issues.append(
                    {
                        "category": "technical_cwv_inp",
                        "severity": "medium",
                        "url": url,
                        "summary": f"High INP on {url}: {inp:.0f}ms (target <= 200ms).",
                        "metrics": item,
                    }
                )
            if cls is not None and cls > 0.1:
                issues.append(
                    {
                        "category": "technical_cwv_cls",
                        "severity": "medium",
                        "url": url,
                        "summary": f"Elevated CLS on {url}: {cls:.3f} (target <= 0.1).",
                        "metrics": item,
                    }
                )

            self._save_snapshot(client_id, "pagespeed", url, item, customer_id=customer_id)

        for sm in gsc_data.get("sitemaps", []):
            if sm.get("errors", 0) > 0 or sm.get("warnings", 0) > 0:
                issues.append(
                    {
                        "category": "technical_sitemap",
                        "severity": "high" if sm.get("errors", 0) > 0 else "medium",
                        "url": sm.get("path"),
                        "summary": (
                            f"Sitemap {sm.get('path')} reported {sm.get('errors', 0)} errors "
                            f"and {sm.get('warnings', 0)} warnings."
                        ),
                    }
                )

        for insp in gsc_data.get("url_inspections", []):
            verdict = insp.get("verdict", "UNKNOWN")
            if verdict not in {"PASS", "UNKNOWN"}:
                issues.append(
                    {
                        "category": "technical_index_coverage",
                        "severity": "high",
                        "url": insp.get("url"),
                        "summary": f"GSC Index Coverage issue on {insp.get('url')}: {verdict} ({insp.get('coverage_state')}).",
                    }
                )

        return issues

    def analyze_ranking_movements(
        self,
        *,
        client_id: str,
        gsc_data: dict[str, Any],
        customer_id: int = 1,
    ) -> list[dict[str, Any]]:
        """Compare this week's GSC query/page positions & clicks against last week."""
        current = gsc_data.get("current_queries", [])
        previous = gsc_data.get("previous_queries", [])
        prev_map: dict[tuple[str, str], dict[str, Any]] = {
            (r.get("query", ""), r.get("page", "")): r for r in previous
        }

        movements: list[dict[str, Any]] = []
        for cur in current:
            key = (cur.get("query", ""), cur.get("page", ""))
            prev = prev_map.get(key) or self._get_previous_snapshot(
                client_id, "gsc_query", f"{key[0]}|{key[1]}", customer_id=customer_id
            )
            self._save_snapshot(client_id, "gsc_query", f"{key[0]}|{key[1]}", cur, customer_id=customer_id)

            if not prev:
                continue

            pos_delta = round(float(cur.get("position", 0)) - float(prev.get("position", 0)), 2)
            prev_clicks = float(prev.get("clicks", 0) or 0)
            cur_clicks = float(cur.get("clicks", 0) or 0)
            click_pct = ((cur_clicks - prev_clicks) / prev_clicks) if prev_clicks > 0 else 0.0

            # Note: higher position number = worse ranking
            if pos_delta >= 2.0 or (prev_clicks >= 10 and click_pct <= -0.25):
                movements.append(
                    {
                        "direction": "drop",
                        "query": key[0],
                        "page": key[1],
                        "prev_position": prev.get("position"),
                        "cur_position": cur.get("position"),
                        "position_delta": pos_delta,
                        "prev_clicks": prev_clicks,
                        "cur_clicks": cur_clicks,
                        "summary": (
                            f"Query '{key[0]}' on {key[1]} dropped from pos {prev.get('position')} "
                            f"to {cur.get('position')} (clicks {int(prev_clicks)} -> {int(cur_clicks)})."
                        ),
                    }
                )
            elif pos_delta <= -2.0 or (prev_clicks >= 10 and click_pct >= 0.30):
                movements.append(
                    {
                        "direction": "gain",
                        "query": key[0],
                        "page": key[1],
                        "prev_position": prev.get("position"),
                        "cur_position": cur.get("position"),
                        "position_delta": pos_delta,
                        "prev_clicks": prev_clicks,
                        "cur_clicks": cur_clicks,
                        "summary": (
                            f"Query '{key[0]}' on {key[1]} improved from pos {prev.get('position')} "
                            f"to {cur.get('position')} (clicks {int(prev_clicks)} -> {int(cur_clicks)})."
                        ),
                    }
                )

        movements.sort(key=lambda m: abs(m.get("position_delta", 0)), reverse=True)
        return movements

    def analyze_content_decay(self, *, gsc_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Flag pages losing significant clicks vs the earlier baseline window."""
        current = gsc_data.get("current_queries", [])
        baseline = gsc_data.get("decay_baseline_queries", [])
        if not current or not baseline:
            return []

        cur_by_page: dict[str, float] = {}
        for row in current:
            p = row.get("page", "")
            if p:
                cur_by_page[p] = cur_by_page.get(p, 0.0) + float(row.get("clicks", 0) or 0)

        decay_items: list[dict[str, Any]] = []
        for row in baseline:
            page = row.get("page", "")
            # Baseline is 14-day window; normalize to 7-day equivalent
            base_weekly_clicks = float(row.get("clicks", 0) or 0) / 2.0
            cur_clicks = cur_by_page.get(page, 0.0)
            if base_weekly_clicks >= 15 and cur_clicks < base_weekly_clicks * 0.72:
                drop_pct = round((1 - (cur_clicks / base_weekly_clicks)) * 100, 1)
                decay_items.append(
                    {
                        "page": page,
                        "baseline_weekly_clicks": round(base_weekly_clicks, 1),
                        "current_weekly_clicks": round(cur_clicks, 1),
                        "drop_percent": drop_pct,
                        "summary": (
                            f"Content decay on {page}: weekly clicks fell {drop_pct}% "
                            f"({base_weekly_clicks:.0f} -> {cur_clicks:.0f})."
                        ),
                    }
                )
        decay_items.sort(key=lambda d: d["drop_percent"], reverse=True)
        return decay_items

    def suggest_internal_links(
        self,
        *,
        crawl_data: dict[str, Any],
        struggling_pages: list[str],
        queries_by_page: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        """Recommend relevant internal links from strong pages that don't yet link to a struggling page."""
        pages = crawl_data.get("pages", {})
        inbound = crawl_data.get("inbound_links", {})
        suggestions: list[dict[str, Any]] = []

        for target in struggling_pages[:5]:
            existing_sources = set(inbound.get(target, []))
            target_tokens = set(re.findall(r"[a-z0-9]{4,}", target.lower()))
            for q in queries_by_page.get(target, []):
                target_tokens.update(re.findall(r"[a-z0-9]{4,}", q.lower()))

            for source_url, info in pages.items():
                if source_url == target or source_url in existing_sources:
                    continue
                haystack = f"{info.get('title', '')} {info.get('h1', '')} {info.get('text_snippet', '')}".lower()
                overlap = [tok for tok in target_tokens if tok in haystack]
                if len(overlap) >= 2:
                    suggestions.append(
                        {
                            "source_page": source_url,
                            "target_page": target,
                            "matching_topics": overlap[:5],
                            "summary": (
                                f"Add internal link from {source_url} -> {target} "
                                f"(shared topics: {', '.join(overlap[:4])})."
                            ),
                        }
                    )
                    if len(suggestions) >= 8:
                        return suggestions
        return suggestions

    # ------------------------------------------------------------------
    # Write-capable Proposal Generators (Title/Meta & Review Replies)
    # ------------------------------------------------------------------
    def draft_onpage_proposals(
        self,
        *,
        client_id: str,
        thread_id: str,
        gsc_data: dict[str, Any],
        crawl_data: dict[str, Any],
        customer_id: int = 1,
        customer_name: str = "",
    ) -> list[Proposal]:
        """Draft approval-gated title/meta rewrites for pages with CTR or ranking opportunities."""
        current = gsc_data.get("current_queries", [])
        if not current:
            return []

        # Group queries by page and find highest-impression pages with weak CTR or pos 4-20
        by_page: dict[str, list[dict[str, Any]]] = {}
        for row in current:
            p = row.get("page", "")
            if p:
                by_page.setdefault(p, []).append(row)

        candidates: list[tuple[float, str, list[dict[str, Any]]]] = []
        for page_url, rows in by_page.items():
            total_imp = sum(float(r.get("impressions", 0) or 0) for r in rows)
            total_clicks = sum(float(r.get("clicks", 0) or 0) for r in rows)
            avg_ctr = (total_clicks / total_imp) if total_imp > 0 else 0.0
            avg_pos = sum(float(r.get("position", 0) or 0) for r in rows) / max(len(rows), 1)
            if total_imp >= 100 and (avg_ctr < 0.035 or 4.0 <= avg_pos <= 20.0):
                score = total_imp * (1.0 - min(avg_ctr, 0.5))
                candidates.append((score, page_url, sorted(rows, key=lambda r: r.get("impressions", 0), reverse=True)))

        candidates.sort(key=lambda c: c[0], reverse=True)
        taken = already_drafted(customer_id)
        candidates = [c for c in candidates if ("onpage_update", c[1]) not in taken]
        proposals: list[Proposal] = []
        crawled_pages = crawl_data.get("pages", {})

        for _, page_url, rows in candidates[:2]:
            page_meta = crawled_pages.get(page_url, {})
            current_title = page_meta.get("title") or "(not fetched / unavailable)"
            current_desc = page_meta.get("meta_description") or "(not fetched / unavailable)"
            top_queries = [
                f"{r.get('query')} (pos {r.get('position')}, imp {r.get('impressions')}, ctr {round(r.get('ctr', 0)*100, 1)}%)"
                for r in rows[:5]
            ]
            primary_kw = rows[0].get("query", "").strip()
            total_imp = sum(float(r.get("impressions", 0) or 0) for r in rows)
            total_clicks = sum(float(r.get("clicks", 0) or 0) for r in rows)
            baseline_ctr = round(total_clicks / total_imp, 4) if total_imp > 0 else 0.0
            weight_num = sum(float(r.get("position", 0) or 0) * max(float(r.get("impressions", 0) or 0), 1.0) for r in rows)
            weight_den = sum(max(float(r.get("impressions", 0) or 0), 1.0) for r in rows)
            baseline_pos = round(weight_num / weight_den, 2) if weight_den > 0 else 0.0
            fallback_title = f"{primary_kw.title()} | Proven Guide & Pricing"[:60]
            fallback_desc = (
                f"Compare {primary_kw} options, benchmarks, and practical steps. "
                f"See real results and get started today."
            )[:155]

            llm_out = generate_structured_text(
                system_prompt=(
                    "You are a senior technical & on-page SEO specialist. Write a higher-CTR title tag "
                    "(<= 60 chars) and meta description (<= 155 chars) grounded strictly in the provided "
                    "current metadata and GSC query data. Return JSON keys: title_tag, meta_description, rationale."
                ) + brand_prompt(customer_id),
                user_prompt=(
                    f"URL: {page_url}\n"
                    f"Current title: {current_title}\n"
                    f"Current meta description: {current_desc}\n"
                    f"Top GSC queries: {'; '.join(top_queries)}"
                ),
                fallback={
                    "title_tag": fallback_title,
                    "meta_description": fallback_desc,
                    "rationale": (
                        f"Page receives high impressions for '{primary_kw}' with below-benchmark CTR; "
                        "aligning title front-loading and value proposition improves SERP click-through."
                    ),
                },
            )

            new_title = str(llm_out.get("title_tag") or fallback_title)[:70]
            new_desc = str(llm_out.get("meta_description") or fallback_desc)[:165]
            rationale = str(llm_out.get("rationale") or "")

            proposals.append(
                Proposal(
                    customer_id=customer_id,
                    customer_name=customer_name,
                    thread_id=thread_id,
                    client_id=client_id,
                    agent_name=self.agent_name,
                    channel="seo",
                    action_type="onpage_update",
                    title=f"Optimize title & meta for {page_url}",
                    summary=f"On-page CTR & ranking optimization grounded in top query '{primary_kw}'.",
                    rationale=rationale,
                    before_state={
                        "url": page_url,
                        "title_tag": current_title,
                        "meta_description": current_desc,
                    },
                    after_state={
                        "url": page_url,
                        "title_tag": new_title,
                        "meta_description": new_desc,
                    },
                    payload={
                        "url": page_url,
                        "title_tag": new_title,
                        "meta_description": new_desc,
                        "top_queries": top_queries,
                        "baseline_ctr": baseline_ctr,
                        "baseline_position": baseline_pos,
                        "baseline_clicks": total_clicks,
                        "baseline_impressions": total_imp,
                    },
                    impact_estimate="Expected +15% to +30% organic CTR lift on primary queries",
                    confidence=0.84,
                    mock=False,
                )
            )
        return proposals

    def draft_review_reply_proposals(
        self,
        *,
        client_id: str,
        thread_id: str,
        reviews: list[dict[str, Any]],
        customer_id: int = 1,
        customer_name: str = "",
    ) -> list[Proposal]:
        """Draft approval-gated replies for unanswered negative or notable reviews."""
        proposals: list[Proposal] = []
        # Prioritize unanswered negative/notable reviews (<= 3 stars first, then notable 4-5 star)
        taken = already_drafted(customer_id)
        unanswered = [r for r in reviews if not r.get("has_reply")
                      and ("review_reply", str(r.get("review_id"))) not in taken]
        unanswered.sort(key=lambda r: (int(r.get("rating", 5)), -len(r.get("comment", ""))))

        for rev in unanswered[:3]:
            rating = int(rev.get("rating", 5))
            author = rev.get("author", "Customer")
            comment = rev.get("comment", "")
            platform = rev.get("platform", "google_business_profile")

            if rating <= 3:
                fallback_reply = (
                    f"Hi {author}, thank you for sharing this feedback. We take your experience seriously "
                    f"and would like to make this right. Please reach out to our support team so we can "
                    f"review the details directly."
                )
            else:
                fallback_reply = (
                    f"Thank you so much for the {rating}-star review, {author}! We appreciate your trust "
                    f"and look forward to supporting you again."
                )

            llm_out = generate_structured_text(
                system_prompt=(
                    "You are a thoughtful customer-experience and reputation manager. Draft a polite, "
                    "concise, brand-safe public reply to this customer review. Never invent facts or offer "
                    "unauthorized refunds. Return JSON keys: reply_text, rationale."
                ) + brand_prompt(customer_id),
                user_prompt=(
                    f"Platform: {platform}\nAuthor: {author}\nRating: {rating}/5\n"
                    f"Comment: {comment or '(rating only, no text)'}"
                ),
                fallback={
                    "reply_text": fallback_reply,
                    "rationale": f"Unanswered {rating}-star review on {platform} requiring timely public response.",
                },
            )

            reply_text = str(llm_out.get("reply_text") or fallback_reply)
            proposals.append(
                Proposal(
                    customer_id=customer_id,
                    customer_name=customer_name,
                    thread_id=thread_id,
                    client_id=client_id,
                    agent_name=self.agent_name,
                    channel="reputation",
                    action_type="review_reply",
                    title=f"Reply to {rating}★ {platform} review by {author}",
                    summary=f"Drafted public reply to review '{comment[:100]}'",
                    rationale=str(llm_out.get("rationale") or "Maintain response SLA and local trust signal."),
                    before_state={"review_reply": "(unanswered)", "rating": rating, "platform": platform},
                    after_state={"review_reply": reply_text, "rating": rating, "platform": platform},
                    payload={
                        "platform": platform,
                        "review_id": rev.get("review_id"),
                        "location_id": rev.get("location_id"),
                        "reply_text": reply_text,
                        "author": author,
                        "rating": rating,
                    },
                    impact_estimate="Improves local pack trust and customer retention signal",
                    confidence=0.88,
                    mock=bool(rev.get("mock", False)),
                )
            )
        return proposals

    # ------------------------------------------------------------------
    # Concrete GEO Readiness Checks (/llms.txt + JSON-LD Schema) (F035)
    # ------------------------------------------------------------------
    def fetch_geo_readiness(
        self,
        *,
        site_url: str,
        key_page_url: str | None = None,
        crawl_data: dict[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> dict[str, Any]:
        """Fetch /llms.txt and inspect the homepage/key page for structured JSON-LD schema."""
        if not site_url:
            return {
                "checked": False,
                "llms_txt_checked": False,
                "schema_checked": False,
                "reason": "No website URL configured for GEO readiness check.",
                "errors": [],
            }

        normalized_site = site_url if "://" in site_url else f"https://{site_url}"
        parsed = urlparse(normalized_site)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        llms_url = f"{origin}/llms.txt"
        target_page = key_page_url or normalized_site
        if "://" not in target_page:
            target_page = f"https://{target_page}"

        llms_checked = False
        llms_present = False
        llms_snippet = ""
        schema_checked = False
        schema_types: list[str] = []
        errors: list[str] = []

        # Reuse crawled schema if the exact key page was already crawled
        crawled_pages = (crawl_data or {}).get("pages", {})
        if target_page in crawled_pages and "json_ld_types" in crawled_pages[target_page]:
            schema_checked = True
            schema_types = list(crawled_pages[target_page].get("json_ld_types") or [])

        client_kwargs: dict[str, Any] = {
            "timeout": 8.0,
            "follow_redirects": True,
            "headers": {"User-Agent": "MarketingLeap-GEOBot/1.0"},
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        with httpx.Client(**client_kwargs) as client:
            # 1. Check /llms.txt
            try:
                resp = client.get(llms_url)
                if resp.status_code == 200:
                    ctype = resp.headers.get("content-type", "").lower()
                    body = (resp.text or "").strip()
                    looks_html = "text/html" in ctype or body.lower().startswith(("<!doctype", "<html"))
                    llms_checked = True
                    llms_present = bool(body) and not looks_html
                    llms_snippet = body[:300] if llms_present else ""
                elif resp.status_code in {404, 410}:
                    llms_checked = True
                    llms_present = False
                else:
                    errors.append(f"GET {llms_url} returned HTTP {resp.status_code}.")
            except Exception as exc:
                errors.append(f"Failed checking {llms_url}: {exc}")

            # 2. Check homepage/key page for JSON-LD schema if not already parsed from crawl
            if not schema_checked:
                try:
                    page_resp = client.get(target_page)
                    if page_resp.status_code < 400:
                        soup = BeautifulSoup(page_resp.text, "lxml")
                        schema_types = _extract_json_ld_types(soup)
                        schema_checked = True
                    else:
                        errors.append(f"GET {target_page} returned HTTP {page_resp.status_code} during schema check.")
                except Exception as exc:
                    errors.append(f"Failed checking schema on {target_page}: {exc}")

        return {
            "checked": llms_checked or schema_checked,
            "site_url": normalized_site,
            "llms_txt_url": llms_url,
            "llms_txt_checked": llms_checked,
            "llms_txt_present": llms_present,
            "llms_txt_snippet": llms_snippet,
            "schema_checked": schema_checked,
            "schema_url": target_page,
            "schema_types": schema_types,
            "has_structured_schema": bool(schema_types),
            "errors": errors,
        }

    @staticmethod
    def analyze_geo_readiness(geo_readiness: dict[str, Any]) -> list[dict[str, Any]]:
        """Produce distinct [GEO] findings for /llms.txt presence and JSON-LD schema."""
        findings: list[dict[str, Any]] = []
        if not geo_readiness or not geo_readiness.get("checked"):
            reason = (geo_readiness or {}).get("reason") or "GEO domain check unavailable."
            findings.append(
                {
                    "category": "geo_check_skipped",
                    "severity": "info",
                    "url": (geo_readiness or {}).get("site_url", ""),
                    "summary": f"[GEO] {reason}",
                    "mock": False,
                }
            )
            return findings

        if geo_readiness.get("llms_txt_checked"):
            llms_url = geo_readiness.get("llms_txt_url", "/llms.txt")
            if geo_readiness.get("llms_txt_present"):
                findings.append(
                    {
                        "category": "geo_llms_txt_present",
                        "severity": "info",
                        "url": llms_url,
                        "summary": f"[GEO] /llms.txt detected at {llms_url}.",
                        "mock": False,
                    }
                )
            else:
                findings.append(
                    {
                        "category": "geo_missing_llms_txt",
                        "severity": "medium",
                        "url": llms_url,
                        "summary": f"[GEO] Missing /llms.txt at {llms_url}.",
                        "mock": False,
                    }
                )

        if geo_readiness.get("schema_checked"):
            schema_url = geo_readiness.get("schema_url", "")
            types = geo_readiness.get("schema_types") or []
            target_types = {"FAQPage", "Organization", "LocalBusiness", "Corporation"}
            if not types:
                findings.append(
                    {
                        "category": "geo_missing_schema",
                        "severity": "medium",
                        "url": schema_url,
                        "summary": (
                            f"[GEO] No JSON-LD structured schema found on {schema_url} — add Organization "
                            "and FAQPage JSON-LD markup to improve AI search engine citations."
                        ),
                        "mock": False,
                    }
                )
            elif not any(t in target_types for t in types):
                findings.append(
                    {
                        "category": "geo_missing_faq_org_schema",
                        "severity": "low",
                        "url": schema_url,
                        "summary": (
                            f"[GEO] Found JSON-LD ({', '.join(types)}) on {schema_url}, but missing "
                            "Organization or FAQPage schema — add FAQPage/Organization JSON-LD for stronger AI citations."
                        ),
                        "mock": False,
                    }
                )
            else:
                findings.append(
                    {
                        "category": "geo_schema_present",
                        "severity": "info",
                        "url": schema_url,
                        "summary": f"[GEO] Structured JSON-LD schema verified on {schema_url}: {', '.join(types)}.",
                        "mock": False,
                    }
                )

        return findings

    def draft_llms_txt_proposal(
        self,
        *,
        customer_id: int,
        customer_name: str,
        client_id: str,
        thread_id: str,
        site_url: str,
        geo_readiness: dict[str, Any],
        crawl_data: dict[str, Any],
        gsc_data: dict[str, Any],
    ) -> list[Proposal]:
        """If /llms.txt is confirmed missing, draft a grounded llms.txt file as an approval-gated proposal."""
        if not geo_readiness.get("llms_txt_checked") or geo_readiness.get("llms_txt_present"):
            return []

        llms_url = geo_readiness.get("llms_txt_url") or f"{site_url.rstrip('/')}/llms.txt"
        if ("llms_txt_publish", llms_url) in already_drafted(customer_id):
            return []
        parsed = urlparse(site_url if "://" in site_url else f"https://{site_url}")
        host = parsed.netloc or customer_name

        # Gather real key pages from crawl_data + GSC queries
        key_pages: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        for url, info in (crawl_data.get("pages") or {}).items():
            if url in seen_urls:
                continue
            seen_urls.add(url)
            key_pages.append(
                {
                    "url": url,
                    "title": info.get("title") or info.get("h1") or url,
                    "desc": info.get("meta_description") or info.get("text_snippet", "")[:120],
                }
            )
        for row in gsc_data.get("current_queries", [])[:8]:
            u = row.get("page", "")
            if u and u not in seen_urls:
                seen_urls.add(u)
                key_pages.append(
                    {
                        "url": u,
                        "title": row.get("query", u).title(),
                        "desc": f"Primary topic: {row.get('query', '')}",
                    }
                )

        if not key_pages and site_url:
            key_pages.append({"url": site_url, "title": f"{customer_name} Homepage", "desc": f"Official website for {customer_name}."})

        page_lines = "\n".join(
            f"- [{p['title']}]({p['url']}): {p['desc']}" for p in key_pages[:10]
        )
        fallback_llms_txt = "\n".join(
            [
                f"# {customer_name}",
                "",
                f"> Official documentation and product overview for {customer_name} ({host}).",
                "",
                "## Key Pages",
                page_lines,
            ]
        )

        llm_out = generate_structured_text(
            system_prompt=(
                "You are a technical GEO (Generative Engine Optimization) specialist. Draft a clean, "
                "accurate /llms.txt markdown file following the llms.txt standard (# Name, > Summary, "
                "## Key Pages with [Title](URL): description), grounded strictly in the provided pages. "
                "Return JSON keys: llms_txt, rationale."
            ),
            user_prompt=(
                f"Brand: {customer_name}\nWebsite: {site_url}\nDiscovered pages:\n{page_lines}"
            ),
            fallback={
                "llms_txt": fallback_llms_txt,
                "rationale": f"/llms.txt is missing on {host}; adding it guides AI crawlers and generative engines to authoritative pages.",
            },
        )
        proposed_content = str(llm_out.get("llms_txt") or fallback_llms_txt).strip()
        rationale = str(llm_out.get("rationale") or f"Improve AI search engine retrieval and citation readiness on {host}.")

        return [
            Proposal(
                customer_id=customer_id,
                customer_name=customer_name,
                thread_id=thread_id,
                client_id=client_id,
                agent_name=self.agent_name,
                channel="geo",
                action_type="llms_txt_publish",
                title=f"[GEO] Create /llms.txt for {host}",
                summary=f"[GEO] /llms.txt is missing at {llms_url}; drafted site summary and key pages for approval.",
                rationale=rationale,
                before_state={"path": "/llms.txt", "llms_txt": "(missing)"},
                after_state={"path": "/llms.txt", "llms_txt": proposed_content},
                payload={
                    "site_url": site_url,
                    "llms_txt_url": llms_url,
                    "llms_txt_content": proposed_content,
                },
                impact_estimate="Improves brand discoverability and citation accuracy in ChatGPT, Perplexity, and AI Overviews",
                confidence=0.86,
                mock=False,
            )
        ]

    # ------------------------------------------------------------------
    # Weekly Digest Formatter
    # ------------------------------------------------------------------
    @staticmethod
    def format_weekly_digest(
        *,
        client_id: str,
        site_url: str,
        tech_issues: list[dict[str, Any]],
        ranking_movements: list[dict[str, Any]],
        keyword_gaps: list[dict[str, Any]],
        seo_provider_note: str | None,
        decay_items: list[dict[str, Any]],
        internal_links: list[dict[str, Any]],
        crawl_hygiene: dict[str, Any],
        geo_data: dict[str, Any],
        geo_readiness_findings: list[dict[str, Any]] | None = None,
        proposals: list[Proposal],
        errors: list[str],
        search_checked: bool = True,
        speed_checked: bool = True,
    ) -> str:
        """Render a single Telegram-friendly weekly SEO & Visibility digest.

        A section that had no data says "not checked", never that all is well.
        """
        # LLM executive summary (prepended if LLM is available)
        narrative = ""
        try:
            from core.llm import generate_structured_text
            top_tech = "; ".join(i["summary"] for i in tech_issues[:3]) or "none"
            top_rank = "; ".join(m["summary"] for m in ranking_movements[:3]) or "no major movements"
            top_gaps = "; ".join(f"{g['keyword']} (vol {g.get('volume',0)})" for g in keyword_gaps[:3]) or "none found"
            llm_out = generate_structured_text(
                system_prompt=(
                    "You are a concise SEO account manager. Write a 2-3 sentence executive summary "
                    "of this week's SEO performance for the client. Be specific, positive where warranted, "
                    "and flag the single most important action item. Respond with JSON: {\"summary\": \"...\"}."
                ),
                user_prompt=(
                    f"Site: {site_url}\n"
                    f"Technical issues: {top_tech}\n"
                    f"Ranking movements: {top_rank}\n"
                    f"Keyword gaps vs competitors: {top_gaps}\n"
                    f"Proposals staged: {len(proposals)}"
                ),
                fallback={"summary": ""},
            )
            narrative = str(llm_out.get("summary") or "").strip() if search_checked or speed_checked else ""
        except Exception:
            pass

        lines = [
            f"Weekly SEO & Visibility Digest — {client_id}",
            f"Site: {site_url or '(not configured)'}",
        ]
        if narrative:
            lines += ["", f"Summary: {narrative}"]
        tech_count = f"{len(tech_issues)} issues" if tech_issues or search_checked or speed_checked else "not checked"
        lines += [
            "",
            f"1. Technical Health ({tech_count})",
        ]
        for item in tech_issues[:5]:
            lines.append(f"  - [{item['severity'].upper()}] {item['summary']}")
        if not tech_issues and (search_checked or speed_checked):
            lines.append("  - No technical or Core Web Vitals regressions detected.")
        if not speed_checked:
            lines.append("  - Page speed: not checked, no result was returned.")
        if not search_checked:
            lines.append("  - Search Console (sitemaps, indexing): not checked, it is not connected or could not be read.")

        movement_count = f"{len(ranking_movements)} notable shifts" if search_checked else "not checked"
        lines.append(f"\n2. Ranking Movements ({movement_count})")
        if ranking_movements:
            for m in ranking_movements[:5]:
                lines.append(f"  - [{m['direction'].upper()}] {m['summary']}")
        elif search_checked:
            lines.append("  - No significant week-over-week ranking movements detected.")
        else:
            lines.append("  - Not checked: no search data. Connect Google Search Console.")

        lines.append("\n3. Competitor Keyword Gap")
        if seo_provider_note:
            lines.append(f"  - {seo_provider_note}")
        elif keyword_gaps:
            for g in keyword_gaps[:5]:
                lines.append(
                    f"  - '{g['keyword']}' (vol: {g.get('volume', 0)}, comp: {g.get('competitor_domain', '')})"
                )
        else:
            lines.append("  - No competitor keyword gaps found.")

        lines.append(f"\n4. Content Decay & Internal Linking")
        if decay_items:
            for d in decay_items[:3]:
                lines.append(f"  - {d['summary']}")
        elif search_checked:
            lines.append("  - No content decay alerts.")
        else:
            lines.append("  - Content decay: not checked, no search data.")
        if internal_links:
            for ln in internal_links[:3]:
                lines.append(f"  - {ln['summary']}")

        redirects = len(crawl_hygiene.get("redirect_chains", []))
        dupes = len(crawl_hygiene.get("duplicates", []))
        orphans = len(crawl_hygiene.get("orphan_pages", []))
        if crawl_hygiene.get("pages") or redirects or dupes or orphans:
            lines.append(f"  - Crawl hygiene: {redirects} redirect chains, {dupes} duplicate signals, {orphans} orphan pages.")
        else:
            lines.append("  - Crawl hygiene: not checked, no page could be read.")

        lines.append("\n5. GEO Readiness & AI Visibility")
        if geo_readiness_findings:
            for gf in geo_readiness_findings:
                lines.append(f"  - {gf['summary']}")
        if geo_data.get("mock"):
            lines.append(f"  - {geo_data.get('status_note', 'AI visibility tracking not yet connected to a live provider.')}")
        else:
            for eng in geo_data.get("engines", []):
                lines.append(
                    f"  - {eng['engine']}: mention rate {int(eng['brand_mention_rate']*100)}%, "
                    f"citation share {int(eng['citation_share']*100)}%"
                )

        lines.append(f"\n6. Staged Approval Proposals ({len(proposals)})")
        if proposals:
            for p in proposals:
                lines.append(f"  - [{p.action_type}] {p.title} (ID: {p.proposal_id})")
        else:
            lines.append("  - No write proposals staged this run.")

        if errors:
            lines.append("\nConnector Notes / Warnings:")
            for err in errors[:5]:
                lines.append(f"  - {err}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # LangGraph Nodes: Analyze -> Approval Gate -> Execute
    # ------------------------------------------------------------------
    def run_analysis(self, state: AgentState) -> dict[str, Any]:
        """Pull signals across all Phase 1 connectors strictly scoped to customer_id, analyze, and stage proposals."""
        customer_id = int(state.get("customer_id") or 1)
        cust = get_customer(customer_id)
        customer_name = state.get("customer_name") or (cust["name"] if cust else f"Customer #{customer_id}")
        client_id = state.get("client_id") or str(customer_id)
        thread_id = state.get("thread_id") or state.get("run_id") or "seo-run"
        params = state.get("params") or {}
        errors: list[str] = list(state.get("errors") or [])

        if is_client_paused(client_id, "seo", customer_id=customer_id):
            msg = f"[{customer_name}] Customer or 'seo' channel is paused."
            log_event(
                event_type="agent_skipped_paused",
                customer_id=customer_id,
                client_id=client_id,
                agent_name=self.agent_name,
                thread_id=thread_id,
                summary=msg,
            )
            return {"insights": [], "proposals": [], "digest_markdown": msg, "errors": errors + [msg]}

        # Strictly build connectors from THIS customer's stored credentials (no cross-tenant leakage)
        bundle = build_customer_connectors(customer_id)
        cfg = bundle["config"]
        gsc_conn = bundle["gsc_ga4"]
        psi_conn = bundle["pagespeed"]
        seo_prov_conn = bundle["seo_provider"]
        gbp_conn = bundle["gbp"]
        tp_conn = bundle["trustpilot"]
        geo_conn = bundle["geo"]

        site_url = params.get("site_url") or cfg.get("gsc_site_url") or cfg.get("website_url") or ""
        ga4_id = params.get("ga4_property_id") or cfg.get("ga4_property_id") or ""
        psi_urls = params.get("urls") or ([site_url] if site_url else [])

        # 1. GSC + GA4 (or pre-supplied test/replay data)
        gsc_data = params.get("gsc_data_override") or gsc_conn.fetch_data(
            site_url=site_url,
            ga4_property_id=ga4_id,
            inspect_urls=psi_urls[:5],
        )
        errors.extend(gsc_data.get("errors", []))

        # 2. PageSpeed Insights
        psi_data = params.get("pagespeed_data_override") or (
            psi_conn.fetch_data(urls=psi_urls[:3]) if psi_urls else {"results": [], "errors": []}
        )
        errors.extend(psi_data.get("errors", []))

        # 3. Paid SEO provider (Semrush/Ahrefs) — graceful degradation
        comp_list = params.get("competitors") or [
            d.strip() for d in (cfg.get("seo_competitor_domains") or "").split(",") if d.strip()
        ]
        seo_comp_data = params.get("seo_provider_override") or (
            seo_prov_conn.fetch_data(
                site_url=site_url or "example.com",
                competitors=comp_list,
            )
        )
        seo_provider_note = None if seo_comp_data.get("available") else seo_comp_data.get("reason")

        # 4. Lightweight crawl for current title/meta, duplicates, redirect chains, orphans, link graph
        crawl_seeds = list(dict.fromkeys([u for u in ([site_url] + [r.get("page", "") for r in gsc_data.get("current_queries", [])[:5]]) if u]))
        crawl_data = params.get("crawl_data_override") or (
            self.crawler.crawl(crawl_seeds[:3]) if crawl_seeds else {"pages": {}, "redirect_chains": [], "duplicates": [], "orphan_pages": [], "errors": []}
        )

        # 5. GBP + Trustpilot reviews & listing NAP
        gbp_data = params.get("gbp_data_override") or gbp_conn.fetch_data(
            location_id=params.get("gbp_location_id") or cfg.get("gbp_location_id") or None
        )
        tp_data = params.get("trustpilot_data_override") or tp_conn.fetch_data(
            business_unit_id=params.get("trustpilot_business_unit_id") or cfg.get("trustpilot_business_unit_id") or None
        )
        all_reviews = list(gbp_data.get("reviews", [])) + list(tp_data.get("reviews", [])) + list(params.get("seeded_reviews", []))

        # 6. GEO / AI Visibility placeholder + Concrete GEO readiness checks (F035)
        geo_data = geo_conn.fetch_data(site_url=site_url, brand_name=params.get("brand_name", customer_name))
        tracked = visibility_summary(customer_id)
        if tracked["answers_counted"]:
            geo_data["status_note"] = (
                f"AI visibility: named in {tracked['mention_rate']}% of {tracked['answers_counted']} tracked AI answers."
            )
        geo_readiness = params.get("geo_readiness_override")
        if geo_readiness is None:
            geo_readiness = self.fetch_geo_readiness(
                site_url=site_url,
                key_page_url=params.get("geo_key_page_url"),
                crawl_data=crawl_data,
            )
        errors.extend(geo_readiness.get("errors", []))
        geo_readiness_findings = self.analyze_geo_readiness(geo_readiness)

        # Run detectors
        tech_issues = self.analyze_technical_health(
            client_id=client_id, psi_data=psi_data, gsc_data=gsc_data, customer_id=customer_id
        )
        ranking_movements = self.analyze_ranking_movements(
            client_id=client_id, gsc_data=gsc_data, customer_id=customer_id
        )
        decay_items = self.analyze_content_decay(gsc_data=gsc_data)

        queries_by_page: dict[str, list[str]] = {}
        for row in gsc_data.get("current_queries", []):
            p = row.get("page", "")
            if p and row.get("query"):
                queries_by_page.setdefault(p, []).append(row["query"])

        struggling_pages = list(
            dict.fromkeys(
                [m["page"] for m in ranking_movements if m["direction"] == "drop" and m.get("page")]
                + [d["page"] for d in decay_items if d.get("page")]
            )
        )
        internal_links = self.suggest_internal_links(
            crawl_data=crawl_data,
            struggling_pages=struggling_pages,
            queries_by_page=queries_by_page,
        )

        # Stage approval-gated write proposals
        proposals: list[Proposal] = []
        drafting = not params.get("skip_drafts")
        if drafting:
            proposals.extend(
                self.draft_onpage_proposals(
                    client_id=client_id,
                    thread_id=thread_id,
                    gsc_data=gsc_data,
                    crawl_data=crawl_data,
                    customer_id=customer_id,
                    customer_name=customer_name,
                )
            )
            proposals.extend(
                self.draft_review_reply_proposals(
                    client_id=client_id,
                    thread_id=thread_id,
                    reviews=all_reviews,
                    customer_id=customer_id,
                    customer_name=customer_name,
                )
            )
            proposals.extend(
                self.draft_llms_txt_proposal(
                    customer_id=customer_id,
                    customer_name=customer_name,
                    client_id=client_id,
                    thread_id=thread_id,
                    site_url=site_url,
                    geo_readiness=geo_readiness,
                    crawl_data=crawl_data,
                    gsc_data=gsc_data,
                )
            )

        digest = self.format_weekly_digest(
            client_id=customer_name,
            site_url=site_url,
            tech_issues=tech_issues,
            ranking_movements=ranking_movements,
            keyword_gaps=seo_comp_data.get("keyword_gaps", []),
            seo_provider_note=seo_provider_note,
            decay_items=decay_items,
            internal_links=internal_links,
            crawl_hygiene=crawl_data,
            geo_data=geo_data,
            geo_readiness_findings=geo_readiness_findings,
            proposals=proposals,
            errors=errors,
            search_checked=gsc_data.get("configured", True) is not False
            and bool(gsc_data.get("current_queries") or gsc_data.get("previous_queries")),
            speed_checked=bool(psi_data.get("results")),
        )

        insights: list[dict[str, Any]] = [
            *[{"type": "technical_health", **i} for i in tech_issues],
            *[{"type": "ranking_movement", **m} for m in ranking_movements],
            *[{"type": "content_decay", **d} for d in decay_items],
            *[{"type": "internal_linking", **l} for l in internal_links],
            *[{"type": "geo_readiness", "channel": "geo", **gf} for gf in geo_readiness_findings],
            {
                "type": "geo_visibility_placeholder",
                "channel": "geo",
                "mock": True,
                "status_note": geo_data.get("status_note"),
                "engines": geo_data.get("engines", []),
            },
        ]

        log_event(
            event_type="seo_analysis_completed",
            customer_id=customer_id,
            client_id=client_id,
            agent_name=self.agent_name,
            thread_id=thread_id,
            summary=f"[{customer_name}] Completed SEO & Visibility analysis: {len(insights)} insights, {len(proposals)} proposals.",
            details={"task_type": state.get("task_type", "weekly_digest"), "site_url": site_url},
        )

        return {
            "signals": {
                "gsc_ga4": gsc_data,
                "pagespeed": psi_data,
                "seo_provider": seo_comp_data,
                "gbp_listing": gbp_data.get("listing"),
                "reviews_count": len(all_reviews),
                "geo_visibility": geo_data,
                "geo_readiness": geo_readiness,
            },
            "insights": insights,
            "proposals": [p.model_dump(mode="json") for p in proposals],
            "digest_markdown": digest,
            "mock": False,
            "errors": errors,
        }

    def execute_approved(self, state: AgentState) -> dict[str, Any]:
        """Execute approved proposals strictly via this customer's own connectors."""
        customer_id = int(state.get("customer_id") or 1)
        bundle = build_customer_connectors(customer_id)
        wp_conn = bundle["wordpress"]
        tp_conn = bundle["trustpilot"]
        gbp_conn = bundle["gbp"]

        proposals = state.get("proposals") or []
        results: list[dict[str, Any]] = []

        for p_dict in proposals:
            pid = p_dict["proposal_id"]
            status = p_dict.get("status")
            if status != ProposalStatus.APPROVED.value:
                results.append({"proposal_id": pid, "status": status, "skipped": True})
                continue

            action_type = p_dict.get("action_type")
            payload = p_dict.get("payload") or {}

            if action_type == "onpage_update":
                write_res = wp_conn.execute_action("onpage_update", payload)
            elif action_type == "llms_txt_publish":
                write_res = wp_conn.execute_action("llms_txt_publish", payload)
            elif action_type == "review_reply":
                platform = payload.get("platform", "google_business_profile")
                if platform == "trustpilot":
                    write_res = tp_conn.execute_action("review_reply", payload)
                else:
                    write_res = gbp_conn.execute_action("review_reply", payload)
            else:
                write_res = None

            if write_res is None:
                final_status = ProposalStatus.APPROVED_MANUAL
                res_dict = {"message": f"Approved — apply manually ({action_type}).", "manual_required": True}
            elif write_res.manual_required:
                final_status = ProposalStatus.APPROVED_MANUAL
                res_dict = {
                    "success": write_res.success,
                    "manual_required": True,
                    "message": write_res.message,
                    "data": write_res.data,
                }
            elif write_res.success:
                final_status = ProposalStatus.EXECUTED
                res_dict = {
                    "success": True,
                    "manual_required": False,
                    "external_id": write_res.external_id,
                    "message": write_res.message,
                    "data": write_res.data,
                }
            else:
                final_status = ProposalStatus.FAILED
                res_dict = {
                    "success": False,
                    "manual_required": True,
                    "message": write_res.message,
                    "data": write_res.data,
                }

            mark_proposal_executed(
                proposal_id=pid,
                status=final_status,
                execution_result=res_dict,
                actor=p_dict.get("decided_by") or "system",
            )
            if action_type == "onpage_update" and final_status in {ProposalStatus.EXECUTED, ProposalStatus.APPROVED_MANUAL}:
                from core.outcomes import record_before_outcome_snapshot

                record_before_outcome_snapshot(proposal_id=pid)
            results.append({"proposal_id": pid, "final_status": final_status.value, **res_dict})

        return {"execution_results": results}
