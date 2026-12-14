"""Tests for F036 — white-label client-facing weekly report export, PDF/share link, and no fabricated data."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from api.main import app
from core.config import get_settings
from core.outcomes import run_onpage_outcome_tracking
from db.database import get_db
from db.models import ProposalRecord


def test_f036_empty_customer_report_does_not_fabricate_numbers():
    client = TestClient(app)
    c2 = client.post("/customers", json={"name": "Blank Canvas Co", "website_url": "https://blank.example"}).json()["customer"]

    rep = client.get(f"/customers/{c2['id']}/report").json()
    assert rep["customer"]["name"] == "Blank Canvas Co"
    assert rep["has_any_data"] is False
    assert rep["summary"]["runs_count"] is None
    assert rep["summary"]["proposals_count"] is None
    assert rep["summary"]["outcomes_tracked_count"] is None
    assert rep["email_configured"] is False

    html_res = client.get("/reports/client", params={"customer_id": c2["id"]})
    assert html_res.status_code == 200
    assert "Blank Canvas Co" in html_res.text
    # Must NEVER expose agency APP_NAME on the white-label client report
    assert "Marketing Automation Leap" not in html_res.text
    assert "Download as PDF" in html_res.text
    assert "No data yet" in html_res.text


def test_f036_populated_report_includes_f031_outcomes_and_stays_tenant_scoped():
    client = TestClient(app)
    acme = client.post("/customers", json={"name": "Acme Corp", "website_url": "https://acme.example"}).json()["customer"]
    other = client.post("/customers", json={"name": "Other Co", "website_url": "https://other.example"}).json()["customer"]

    run = client.post(
        "/agents/seo-visibility/weekly-digest",
        json={
            "customer_id": acme["id"],
            "params": {
                "site_url": "https://acme.example/",
                "urls": ["https://acme.example/pricing"],
                "gsc_data_override": {
                    "configured": True,
                    "current_queries": [
                        {
                            "query": "acme pricing",
                            "page": "https://acme.example/pricing",
                            "clicks": 18,
                            "impressions": 2000,
                            "ctr": 0.009,
                            "position": 9.4,
                        }
                    ],
                    "previous_queries": [
                        {
                            "query": "acme pricing",
                            "page": "https://acme.example/pricing",
                            "clicks": 40,
                            "impressions": 2000,
                            "ctr": 0.02,
                            "position": 5.0,
                        }
                    ],
                    "decay_baseline_queries": [],
                    "sitemaps": [{"path": "https://acme.example/sitemap.xml", "errors": 1, "warnings": 0}],
                    "url_inspections": [],
                    "errors": [],
                },
                "pagespeed_data_override": {"configured": True, "results": [], "errors": []},
                "crawl_data_override": {
                    "pages": {
                        "https://acme.example/pricing": {
                            "url": "https://acme.example/pricing",
                            "title": "Pricing",
                            "meta_description": "Plans",
                            "h1": "Pricing",
                            "text_snippet": "pricing",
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
            },
        },
    ).json()

    onpage_prop = next(p for p in run["proposals"] if p["action_type"] == "onpage_update")
    pid = onpage_prop["proposal_id"]
    client.post(f"/proposals/{pid}/decide", json={"decision": "approve", "actor": "anand"})

    with get_db() as db:
        rec = db.get(ProposalRecord, pid)
        exec_time = rec.updated_at or datetime.now(timezone.utc)
        if exec_time.tzinfo is None:
            exec_time = exec_time.replace(tzinfo=timezone.utc)

    run_onpage_outcome_tracking(
        as_of=exec_time + timedelta(days=14, hours=1),
        gsc_rows_override={acme["id"]: [{"page": "https://acme.example/pricing", "clicks": 48, "impressions": 2000, "ctr": 0.024, "position": 5.1}]},
    )

    acme_rep = client.get(f"/customers/{acme['id']}/report").json()
    assert acme_rep["has_any_data"] is True
    assert acme_rep["summary"]["runs_count"] == 1
    assert acme_rep["summary"]["outcomes_tracked_count"] == 1
    assert len(acme_rep["sections"]["technical_health"]) >= 1
    assert len(acme_rep["sections"]["ranking_movements"]) >= 1
    assert acme_rep["sections"]["outcomes"][0]["ctr_delta"] == 0.015

    # Other customer remains cleanly isolated with zero data
    other_rep = client.get(f"/customers/{other['id']}/report").json()
    assert other_rep["has_any_data"] is False

    # Email endpoint returns clean 400 when SMTP isn't configured
    email_res = client.post(
        f"/customers/{acme['id']}/report/send-email",
        json={"to_email": "client@acme.example"},
    )
    assert email_res.status_code == 400


def test_f036_shareable_link_works_read_only_without_agency_login():
    os.environ["AUTH_ENABLED"] = "true"
    get_settings.cache_clear()
    try:
        authed = TestClient(app)
        assert authed.post("/auth/login", json={"username": "admin", "password": "test-pass-123"}).status_code == 200

        # /reports builder requires auth, verified via anon client
        anon = TestClient(app)
        assert anon.get("/reports", follow_redirects=False).status_code == 302
        assert anon.get("/reports/client?customer_id=1", follow_redirects=False).status_code == 302

        share = authed.post("/customers/1/report/share-link", json={}).json()
        share_url = share["share_url"]

        # Shared URL opens white-label report without agency session
        public_res = anon.get(share_url)
        assert public_res.status_code == 200
        assert "Example.com (Demo Site)" in public_res.text
        assert "Marketing Automation Leap" not in public_res.text

        # Tampered token rejected
        assert anon.get("/reports/shared?token=invalid.token").status_code == 403
    finally:
        os.environ["AUTH_ENABLED"] = "false"
        get_settings.cache_clear()
