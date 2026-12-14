"""Tests for F035 — concrete GEO readiness checks (/llms.txt + JSON-LD schema + WordPress publish)."""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from agents.seo_visibility_agent import SEOVisibilityAgent
from api.main import app
from connectors.wordpress_cms import WordPressCMSConnector
from core.state import ProposalStatus


def test_f035_fetch_geo_readiness_detects_missing_and_present_llms_and_json_ld():
    agent = SEOVisibilityAgent()

    # 1. Missing /llms.txt (404) + homepage without JSON-LD
    def missing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/llms.txt":
            return httpx.Response(404, text="Not Found")
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><head><title>Home</title></head><body>Hi</body></html>")

    res_missing = agent.fetch_geo_readiness(
        site_url="https://geo-test.example/",
        transport=httpx.MockTransport(missing_handler),
    )
    assert res_missing["checked"] is True
    assert res_missing["llms_txt_checked"] is True
    assert res_missing["llms_txt_present"] is False
    assert res_missing["schema_checked"] is True
    assert res_missing["has_structured_schema"] is False

    # 2. Soft-404 HTML at /llms.txt + @graph Organization & FAQPage JSON-LD on homepage
    html_with_schema = """
    <html><head>
      <script type="application/ld+json">
        {"@context": "https://schema.org", "@graph": [{"@type": "Organization", "name": "Geo Co"}, {"@type": "FAQPage"}]}
      </script>
    </head><body></body></html>
    """

    def soft404_and_schema(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/llms.txt":
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<!doctype html><html><body>404</body></html>")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html_with_schema)

    res_soft = agent.fetch_geo_readiness(
        site_url="https://geo-test.example/",
        transport=httpx.MockTransport(soft404_and_schema),
    )
    assert res_soft["llms_txt_present"] is False
    assert res_soft["schema_types"] == ["Organization", "FAQPage"]

    # 3. Valid /llms.txt present
    def valid_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/llms.txt":
            return httpx.Response(200, headers={"content-type": "text/plain"}, text="# Geo Co\n> AI-ready summary.")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html_with_schema)

    res_ok = agent.fetch_geo_readiness(
        site_url="https://geo-test.example/",
        transport=httpx.MockTransport(valid_handler),
    )
    assert res_ok["llms_txt_present"] is True
    assert "Organization" in res_ok["schema_types"]


def test_f035_missing_llms_txt_and_schema_stage_geo_proposal_and_surface_in_digest_history_report():
    client = TestClient(app)
    run = client.post(
        "/agents/seo-visibility/weekly-digest",
        json={
            "customer_id": 1,
            "params": {
                "site_url": "https://example.com/",
                "gsc_data_override": {
                    "configured": True,
                    "current_queries": [
                        {
                            "query": "ai marketing automation",
                            "page": "https://example.com/features",
                            "clicks": 35,
                            "impressions": 400,
                            "ctr": 0.0875,
                            "position": 3.2,
                        }
                    ],
                    "previous_queries": [],
                    "decay_baseline_queries": [],
                    "sitemaps": [],
                    "url_inspections": [],
                    "errors": [],
                },
                "pagespeed_data_override": {"configured": True, "results": [], "errors": []},
                "crawl_data_override": {
                    "pages": {
                        "https://example.com/": {
                            "url": "https://example.com/",
                            "title": "Example Home",
                            "meta_description": "Marketing automation tools.",
                            "h1": "Example",
                            "text_snippet": "Example platform",
                            "json_ld_types": [],
                        }
                    },
                    "inbound_links": {},
                    "redirect_chains": [],
                    "duplicates": [],
                    "orphan_pages": [],
                    "errors": [],
                },
                "gbp_data_override": {"configured": True, "listing": None, "reviews": []},
                "trustpilot_data_override": {"configured": True, "reviews": []},
                "geo_readiness_override": {
                    "checked": True,
                    "site_url": "https://example.com/",
                    "llms_txt_url": "https://example.com/llms.txt",
                    "llms_txt_checked": True,
                    "llms_txt_present": False,
                    "schema_checked": True,
                    "schema_url": "https://example.com/",
                    "schema_types": [],
                    "has_structured_schema": False,
                    "errors": [],
                },
            },
        },
    ).json()

    digest = run["digest_markdown"]
    assert "5. GEO Readiness & AI Visibility" in digest
    assert "[GEO] Missing /llms.txt" in digest
    assert "[GEO] No JSON-LD structured schema found" in digest

    geo_props = [p for p in run["proposals"] if p["action_type"] == "llms_txt_publish"]
    assert len(geo_props) == 1
    gp = geo_props[0]
    assert gp["channel"] == "geo"
    assert gp["mock"] is False
    assert gp["title"].startswith("[GEO]")
    assert gp["before_state"]["llms_txt"] == "(missing)"
    assert "## Key Pages" in gp["after_state"]["llms_txt"]
    assert "https://example.com/features" in gp["after_state"]["llms_txt"]

    # Approve when WordPress is not configured -> approved_manual
    dec = client.post(f"/proposals/{gp['proposal_id']}/decide", json={"decision": "approve", "actor": "anand"}).json()
    assert dec["proposal"]["status"] == ProposalStatus.APPROVED_MANUAL.value

    # Audit log for /history tags it as GEO
    logs = client.get("/audit-logs", params={"proposal_id": gp["proposal_id"]}).json()
    assert logs[0]["proposal_channel"] == "geo"
    assert logs[0]["proposal_action_type"] == "llms_txt_publish"

    # Weekly report includes live GEO readiness findings
    rep = client.get("/customers/1/report").json()
    geo_items = rep["sections"]["geo_visibility"]
    assert any(g.get("type") == "geo_readiness" and "[GEO]" in g.get("summary", "") for g in geo_items)


def test_f035_wordpress_llms_txt_publish_when_endpoint_available(monkeypatch):
    def fake_post(self, url, json=None, **kwargs):
        class FakeResp:
            status_code = 201
            headers = {"content-type": "application/json"}

            def raise_for_status(self):
                return None

            def json(self):
                return {"id": "llms-1", "url": "https://wp.example/llms.txt"}

        return FakeResp()

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    wp = WordPressCMSConnector(
        enabled=True,
        base_url="https://wp.example",
        username="admin",
        app_password="app-password-real",
    )
    res = wp.execute_action(
        "llms_txt_publish",
        {"llms_txt_url": "https://wp.example/llms.txt", "llms_txt_content": "# WP Co\n> Summary"},
    )
    assert res.success is True
    assert res.manual_required is False
    assert "Published /llms.txt" in res.message
