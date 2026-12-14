"""Tests for Round 1 features: F018 (APP_NAME), F029 (edit+approve), F024 (reject reason), F030 (polling), F032 (/history)."""

from __future__ import annotations

import os
from datetime import date

from fastapi.testclient import TestClient

from api.main import app
from connectors.telegram import TelegramApprovalConnector
from core.config import get_settings
from core.state import ProposalStatus


def test_f018_app_name_driven_from_config_across_pages_and_health():
    prev = os.environ.get("APP_NAME")
    os.environ["APP_NAME"] = "Custom Agency Studio"
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        for path in ("/", "/settings", "/history"):
            res = client.get(path)
            assert res.status_code == 200
            assert "Custom Agency Studio" in res.text
            assert "{{APP_NAME}}" not in res.text

        h = client.get("/health").json()
        assert h["app_name"] == "Custom Agency Studio"
    finally:
        if prev is None:
            os.environ.pop("APP_NAME", None)
        else:
            os.environ["APP_NAME"] = prev
        get_settings.cache_clear()


def test_f029_inline_edit_and_approve_executes_edited_values():
    client = TestClient(app)
    run = client.post(
        "/agents/seo-visibility/weekly-digest",
        json={
            "customer_id": 1,
            "params": {
                "site_url": "https://example.com/",
                "gsc_data_override": {"configured": True, "current_queries": [], "previous_queries": [], "decay_baseline_queries": [], "sitemaps": [], "url_inspections": [], "errors": []},
                "pagespeed_data_override": {"configured": True, "results": [], "errors": []},
                "crawl_data_override": {"pages": {}, "inbound_links": {}, "redirect_chains": [], "duplicates": [], "orphan_pages": [], "errors": []},
                "gbp_data_override": {"configured": True, "listing": None, "reviews": []},
                "trustpilot_data_override": {"configured": True, "reviews": []},
                "seeded_reviews": [
                    {
                        "platform": "google_business_profile",
                        "review_id": "rev-edit-1",
                        "author": "Alex",
                        "rating": 2,
                        "comment": "Wait time was too long.",
                        "has_reply": False,
                        "mock": False,
                    }
                ],
            },
        },
    ).json()

    prop = run["proposals"][0]
    pid = prop["proposal_id"]
    edited_reply = "Hi Alex, thanks for the feedback — we have fixed the wait time and emailed you a direct line."

    dec = client.post(
        f"/proposals/{pid}/decide",
        json={
            "decision": "edit",
            "actor": "anand",
            "notes": "Tweaked reply tone",
            "edited_after_state": {"review_reply": edited_reply, "reply_text": edited_reply},
        },
    )
    assert dec.status_code == 200
    updated = dec.json()["proposal"]
    assert updated["status"] == ProposalStatus.APPROVED_MANUAL.value
    assert updated["after_state"]["review_reply"] == edited_reply
    assert updated["execution_result"]["data"]["reply_text"] == edited_reply


def test_f024_reject_captures_reason_in_proposal_and_audit_log_including_telegram_reply():
    client = TestClient(app)
    r1 = client.post("/agents/google-ads/run", json={"customer_id": 1}).json()
    pid1 = r1["proposals"][0]["proposal_id"]

    res1 = client.post(
        f"/proposals/{pid1}/decide",
        json={"decision": "reject", "actor": "reviewer", "notes": "Budget frozen until Monday"},
    )
    assert res1.status_code == 200
    assert res1.json()["proposal"]["status"] == ProposalStatus.REJECTED.value
    assert res1.json()["proposal"]["decision_notes"] == "Budget frozen until Monday"

    # Also test Telegram ForceReply rejection reason via webhook
    r2 = client.post("/agents/meta-ads/run", json={"customer_id": 1}).json()
    pid2 = r2["proposals"][0]["proposal_id"]
    wh = client.post(
        "/webhooks/telegram",
        json={
            "update_id": 777,
            "message": {
                "message_id": 55,
                "from": {"id": 9, "username": "anand"},
                "reply_to_message": {"text": f"Please reply with reason for [reject-reason:{pid2}]"},
                "text": "Creative refresh already scheduled",
            },
        },
    )
    assert wh.status_code == 200
    assert wh.json()["decision"] == "reject"
    assert wh.json()["proposal"]["decision_notes"] == "Creative refresh already scheduled"

    logs = client.get("/audit-logs", params={"event_type": "proposal_rejected", "actor": "anand"}).json()
    assert len(logs) == 1
    assert "Creative refresh already scheduled" in logs[0]["summary"]
    assert logs[0]["decision_notes"] == "Creative refresh already scheduled"


def test_f030_telegram_polling_builder_and_keyboard():
    kb = TelegramApprovalConnector.build_approval_keyboard("prop-123")
    callbacks = [btn.callback_data for btn in kb.inline_keyboard[0]]
    assert callbacks == ["approve:prop-123", "reject:prop-123", "reject_reason:prop-123"]

    tg = TelegramApprovalConnector(bot_token="123456:ABCDEF_valid_looking_token", chat_id="999")
    app_poller = tg.build_polling_application()
    assert app_poller is not None


def test_f032_history_page_and_audit_log_filters():
    client = TestClient(app)
    c2 = client.post("/customers", json={"name": "Filter Co", "website_url": "https://filter.co"}).json()["customer"]

    g1 = client.post("/agents/google-ads/run", json={"customer_id": 1}).json()
    m2 = client.post("/agents/meta-ads/run", json={"customer_id": c2["id"]}).json()

    client.post(
        f"/proposals/{g1['proposals'][0]['proposal_id']}/decide",
        json={"decision": "approve", "actor": "alice"},
    )
    client.post(
        f"/proposals/{m2['proposals'][0]['proposal_id']}/decide",
        json={"decision": "reject", "actor": "bob", "notes": "Not aligned"},
    )

    today_str = date.today().isoformat()

    # Filter by customer_id + status + actor + date range
    res = client.get(
        "/audit-logs",
        params={
            "customer_id": c2["id"],
            "status": "rejected",
            "agent_name": "meta_ads_agent",
            "actor": "bob",
            "start_date": today_str,
            "end_date": today_str,
        },
    )
    assert res.status_code == 200
    rows = res.json()
    assert len(rows) == 1
    assert rows[0]["customer_name"] == "Filter Co"
    assert rows[0]["proposal_status"] == "rejected"
    assert rows[0]["decision_notes"] == "Not aligned"

    # Future date filter returns empty
    empty_res = client.get("/audit-logs", params={"start_date": "2099-01-01"}).json()
    assert empty_res == []
