"""Tests for Phase 1B unified SEO & Visibility agent (SEO, reputation, GEO placeholder)."""

from __future__ import annotations

from agents.orchestrator import resume_proposal_decision, run_agent_workflow
from agents.seo_visibility_agent import SEOVisibilityAgent
from connectors.seo_data_provider import SEODataProviderConnector
from connectors.wordpress_cms import WordPressCMSConnector
from core.approval import get_proposal, record_decision
from core.state import ProposalStatus
from db.database import get_db
from db.models import MetricSnapshot


def test_seo_provider_degrades_gracefully_when_disabled():
    provider = SEODataProviderConnector(enabled=False, semrush_api_key="")
    res = provider.fetch_data(site_url="https://example.com")
    assert res["available"] is False
    assert "Skipped competitive SEO analysis" in res["reason"]


def test_wordpress_marks_apply_manually_when_not_configured():
    wp = WordPressCMSConnector(enabled=False)
    res = wp.execute_action(
        "onpage_update",
        {"url": "https://example.com/pricing", "title_tag": "New Pricing Title"},
    )
    assert res.success is True
    assert res.manual_required is True
    assert "apply manually" in res.message.lower()


def test_full_seo_visibility_weekly_digest_and_approval_execution():
    # Seed a prior PageSpeed snapshot (LCP 2.1s) so current 4.8s triggers regression alert
    with get_db() as db:
        db.add(
            MetricSnapshot(
                client_id="demo-site",
                source="pagespeed",
                dimension_key="https://example.com/pricing",
                metrics={"lcp_seconds": 2.1, "inp_ms": 140, "cls": 0.04},
            )
        )

    params = {
        "site_url": "https://example.com/",
        "urls": ["https://example.com/pricing"],
        "gsc_data_override": {
            "configured": True,
            "current_queries": [
                {
                    "query": "marketing automation pricing",
                    "page": "https://example.com/pricing",
                    "clicks": 22,
                    "impressions": 2400,
                    "ctr": 0.009,
                    "position": 9.4,
                },
                {
                    "query": "ai seo workflow",
                    "page": "https://example.com/blog/ai-seo",
                    "clicks": 40,
                    "impressions": 900,
                    "ctr": 0.044,
                    "position": 5.1,
                },
            ],
            "previous_queries": [
                {
                    "query": "marketing automation pricing",
                    "page": "https://example.com/pricing",
                    "clicks": 58,
                    "impressions": 2300,
                    "ctr": 0.025,
                    "position": 4.8,
                }
            ],
            "decay_baseline_queries": [
                {"page": "https://example.com/pricing", "clicks": 160}
            ],
            "sitemaps": [{"path": "https://example.com/sitemap.xml", "errors": 1, "warnings": 0}],
            "url_inspections": [],
            "errors": [],
        },
        "pagespeed_data_override": {
            "configured": True,
            "results": [
                {
                    "url": "https://example.com/pricing",
                    "performance_score": 54.0,
                    "lcp_seconds": 4.8,
                    "inp_ms": 240.0,
                    "cls": 0.06,
                }
            ],
            "errors": [],
        },
        "crawl_data_override": {
            "pages": {
                "https://example.com/pricing": {
                    "url": "https://example.com/pricing",
                    "title": "Pricing - Example",
                    "meta_description": "See our plans.",
                    "h1": "Pricing",
                    "text_snippet": "marketing automation pricing plans and packages",
                },
                "https://example.com/blog/ai-seo": {
                    "url": "https://example.com/blog/ai-seo",
                    "title": "AI SEO Guide",
                    "meta_description": "Learn AI SEO.",
                    "h1": "AI SEO",
                    "text_snippet": "marketing automation pricing comparison and workflow automation",
                },
            },
            "inbound_links": {},
            "redirect_chains": [],
            "duplicates": [],
            "orphan_pages": [],
            "errors": [],
        },
        "gbp_data_override": {"configured": True, "listing": {"title": "Example Co"}, "reviews": []},
        "trustpilot_data_override": {"configured": True, "reviews": []},
        "seeded_reviews": [
            {
                "platform": "google_business_profile",
                "review_id": "rev-neg-1",
                "author": "Ravi K",
                "rating": 2,
                "comment": "Onboarding took longer than expected and support was slow.",
                "has_reply": False,
                "mock": False,
            }
        ],
    }

    run_res = run_agent_workflow(
        target_agent="seo_visibility",
        client_id="demo-site",
        task_type="weekly_digest",
        params=params,
    )

    assert run_res["status"] == "awaiting_approval"
    assert run_res["interrupted"] is True

    digest = run_res["digest_markdown"]
    # Technical issue (CWV LCP jump 2.1s -> 4.8s + sitemap error)
    assert "jumped from 2.1s to 4.8s" in digest
    assert "Sitemap" in digest
    # Ranking movement
    assert "marketing automation pricing" in digest
    assert "dropped from pos 4.8 to 9.4" in digest
    # Content decay
    assert "Content decay" in digest
    # Graceful Semrush/Ahrefs skip note
    assert "Skipped competitive SEO analysis" in digest
    # GEO placeholder slot
    assert "AI visibility tracking not yet connected to a live provider" in digest

    # Proposals should include BOTH an onpage_update and a review_reply
    proposals = run_res["proposals"]
    action_types = {p["action_type"] for p in proposals}
    assert "onpage_update" in action_types
    assert "review_reply" in action_types

    onpage_prop = next(p for p in proposals if p["action_type"] == "onpage_update")
    assert onpage_prop["before_state"]["title_tag"] == "Pricing - Example"
    assert onpage_prop["after_state"]["title_tag"] != "Pricing - Example"

    # Approve both proposals; since WP/GBP aren't live-configured here, both mark APPROVED_MANUAL cleanly
    thread_id = run_res["thread_id"]
    for idx, prop in enumerate(proposals):
        pid = prop["proposal_id"]
        record_decision(proposal_id=pid, decision="approve", actor="anand")
        resume_res = resume_proposal_decision(thread_id=thread_id, proposal_id=pid, decision="approve", actor="anand")
        if idx < len(proposals) - 1:
            assert resume_res["status"] == "partially_decided"
        else:
            assert resume_res["status"] == "completed"

    for prop in proposals:
        updated = get_proposal(prop["proposal_id"])
        assert updated is not None
        assert updated["status"] == ProposalStatus.APPROVED_MANUAL.value
        assert "apply manually" in updated["execution_result"]["message"].lower()
