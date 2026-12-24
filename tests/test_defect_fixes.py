"""Regression tests: token separation, scheduled jobs, review replies, Google connect, approvals after a restart."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

import db.database
from agents import orchestrator
from agents.orchestrator import reset_orchestrator, run_agent_workflow
from api import main
from connectors.google_business_profile import GoogleBusinessProfileConnector
from connectors.seo_data_provider import SEODataProviderConnector
from connectors.telegram import TelegramApprovalConnector
from connectors.trustpilot import TrustpilotConnector
from core.agency_config import set_agency_config
from core.approval import get_proposal
from core.auth import PORTAL_AUDIENCE, create_session_token
from core.config import get_settings
from core.customers import build_customer_connectors, update_customer_integrations
from db.database import get_db
from db.models import CustomerMetricsSnapshot, ReviewReplyProposal, RunHistoryRecord

AGENCY_ROUTES = ["/customers", "/customers/1/settings", "/agency/overview", "/admin/settings", "/proposals"]
REVIEW = {"review_id": "rev-1", "author": "Sam", "rating": 2, "comment": "Slow <delivery> & no_reply", "has_reply": False}


def _enable_auth() -> None:
    os.environ["AUTH_ENABLED"] = "true"
    get_settings.cache_clear()


def _portal_login() -> TestClient:
    admin = TestClient(main.app)
    res = admin.put("/customers/1/portal-credentials", json={"username": "client1", "password": "Passw0rd!!", "enabled": True})
    assert res.status_code == 200
    _enable_auth()
    portal = TestClient(main.app)
    assert portal.post("/portal/auth/login", json={"username": "client1", "password": "Passw0rd!!"}).status_code == 200
    return portal


# ── Agency and portal sessions are separate ──────────────────────────────

def test_portal_token_cannot_open_agency_routes():
    token = _portal_login().cookies["leap_portal_session"]
    for path in AGENCY_ROUTES:
        as_cookie = TestClient(main.app, cookies={"leap_session": token})
        assert as_cookie.get(path).status_code == 401, path
        as_bearer = TestClient(main.app)
        assert as_bearer.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 401, path


def test_agency_token_is_not_a_portal_session_and_both_logins_still_work():
    portal = _portal_login()
    assert portal.get("/portal/api/overview").status_code == 200

    agency = TestClient(main.app)
    res = agency.post("/auth/login", json={"username": "admin", "password": "test-pass-123"})
    assert res.status_code == 200
    assert agency.get("/customers").status_code == 200

    sneaky = TestClient(main.app, cookies={"leap_portal_session": res.json()["access_token"]})
    assert sneaky.get("/portal/api/overview").status_code == 401
    assert create_session_token("1", audience=PORTAL_AUDIENCE) != create_session_token("1")


# ── Scheduled jobs use the customer's real credentials ───────────────────

@pytest.fixture
def seen_keys(monkeypatch):
    """Configure review and SEO credentials; record which keys the connectors are actually given."""
    update_customer_integrations(1, {
        "trustpilot_api_key": "real-tp-key", "trustpilot_api_secret": "real-tp-secret",
        "trustpilot_business_unit_id": "bu-1", "semrush_api_key": "real-semrush-key",
    })
    main.update_customer(1, website_url="https://example.com")
    seen: dict[str, str] = {}

    def fetch_reviews(self, **kwargs):
        seen["trustpilot"] = self.api_key
        return [dict(REVIEW), {**REVIEW, "review_id": "rev-2", "rating": 4, "has_reply": True}]

    def fetch_domain_overview(self, *, site_url):
        seen["semrush"] = self.semrush_api_key
        return {"authority_score": 33, "organic_keywords": 120, "organic_traffic": 900}

    monkeypatch.setattr(TrustpilotConnector, "fetch_reviews", fetch_reviews)
    monkeypatch.setattr(SEODataProviderConnector, "fetch_domain_overview", fetch_domain_overview)
    return seen


def test_daily_kpi_snapshot_job_records_values(seen_keys):
    main._run_daily_kpi_snapshots()
    assert seen_keys == {"trustpilot": "real-tp-key", "semrush": "real-semrush-key"}
    with get_db() as db:
        snap = db.query(CustomerMetricsSnapshot).filter_by(customer_id=1).one()
        assert (snap.reputation_avg, snap.seo_authority, snap.organic_traffic) == (3.0, 33, 900)


def test_reputation_endpoint_uses_real_key(seen_keys):
    body = TestClient(main.app).get("/customers/1/reputation").json()
    assert seen_keys["trustpilot"] == "real-tp-key"
    assert body["trustpilot"]["score"] == 3.0 and body["unanswered_count"] == 1


class _FakeBot:
    sent: list[dict] = []

    def __init__(self, token):
        self.token = token

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_message(self, **kwargs):
        _FakeBot.sent.append(kwargs)
        return SimpleNamespace(message_id=77)


def test_review_reply_job_drafts_with_llm_and_sends_to_telegram(seen_keys, monkeypatch):
    from agents.review_reply_agent import run_review_reply_check_for_all_customers

    model = SimpleNamespace(invoke=lambda messages: SimpleNamespace(content='{"reply": "Sorry Sam, we will fix this."}'))
    monkeypatch.setattr("core.llm.get_chat_model", lambda: model)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    get_settings.cache_clear()
    monkeypatch.setattr("telegram.Bot", _FakeBot)
    _FakeBot.sent = []

    run_review_reply_check_for_all_customers()

    with get_db() as db:
        row = db.query(ReviewReplyProposal).one()
        assert row.draft_reply == "Sorry Sam, we will fix this."
        assert row.telegram_message_id == 77
    assert "&lt;delivery&gt; &amp; no_reply" in _FakeBot.sent[0]["text"]


def _review_draft(platform: str) -> str:
    with get_db() as db:
        row = ReviewReplyProposal(customer_id=1, platform=platform, review_id="rev-1", draft_reply="Thanks!", status="pending")
        db.add(row)
        db.flush()
        return row.id


def _review_status(proposal_id: str) -> str:
    with get_db() as db:
        return db.get(ReviewReplyProposal, proposal_id).status


def test_approved_google_review_reply_is_posted(monkeypatch):
    from agents.review_reply_agent import handle_telegram_callback

    sent = {}

    def execute_action(self, action_type, payload):
        sent.update(payload)
        return SimpleNamespace(success=True, manual_required=False, message="ok")

    monkeypatch.setattr(GoogleBusinessProfileConnector, "execute_action", execute_action)
    pid = _review_draft("google")
    handle_telegram_callback(f"rrp:approve:{pid}")
    assert _review_status(pid) == "posted"
    assert sent == {"platform": "google_business_profile", "review_id": "rev-1", "reply_text": "Thanks!"}


def test_review_reply_buttons_work_in_polling_mode():
    pid = _review_draft("trustpilot")
    app = TelegramApprovalConnector(bot_token="123:test", chat_id="42").build_polling_application()
    on_button = next(h.callback for group in app.handlers.values() for h in group if type(h).__name__ == "CallbackQueryHandler")
    edits: list[str] = []

    async def answer():
        return None

    async def edit_message_text(text):
        edits.append(text)

    query = SimpleNamespace(
        data=f"rrp:reject:{pid}", answer=answer, edit_message_text=edit_message_text,
        from_user=SimpleNamespace(username="anand", id=1), message=SimpleNamespace(text="Draft"),
    )
    asyncio.run(on_button(SimpleNamespace(callback_query=query), None))
    assert _review_status(pid) == "rejected"
    assert edits == ["Draft\n\nSkipped ✗ by @anand"]


# ── Google one-click connect ─────────────────────────────────────────────

def test_google_connect_stores_a_usable_token(monkeypatch):
    set_agency_config("google_oauth_client_id", "app-id")
    set_agency_config("google_oauth_client_secret", "app-secret")
    monkeypatch.setattr("requests.post", lambda *a, **k: SimpleNamespace(json=lambda: {"refresh_token": "rt-1"}))

    res = TestClient(main.app).get(
        f"/auth/google/callback?code=abc&state={main._make_google_state(1)}", follow_redirects=False
    )
    assert res.status_code == 302 and "google_connected=1" in res.headers["location"]
    gsc = build_customer_connectors(1)["gsc_ga4"]
    assert (gsc.client_id, gsc.client_secret, gsc.refresh_token) == ("app-id", "app-secret", "rt-1")


# ── Approvals after a restart ────────────────────────────────────────────

def _restart() -> None:
    """What a process restart does to the in-memory workflow state."""
    db.database._checkpointer = MemorySaver()
    reset_orchestrator()


def _decide(proposal_id: str, decision: str = "approve"):
    return TestClient(main.app).post(f"/proposals/{proposal_id}/decide", json={"decision": decision, "actor": "lead"})


def _run_status(thread_id: str) -> str:
    with get_db() as session:
        return session.query(RunHistoryRecord).filter_by(thread_id=thread_id).one().status


def test_approval_after_restart_is_executed_once():
    run = run_agent_workflow(target_agent="google_ads")
    ids = [p["proposal_id"] for p in run["proposals"]]
    first, rest = ids[0], ids[1:]
    _restart()

    res = _decide(first)
    assert res.status_code == 200
    for pid in rest:
        assert _decide(pid, "reject").status_code == 200

    done = get_proposal(first)
    assert done["status"] == "executed" and done["execution_result"]["success"] is True
    assert _run_status(run["thread_id"]) == "completed"
    assert _decide(first).status_code == 400


def test_failed_execution_after_restart_is_visible(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("ad platform unavailable")

    run = run_agent_workflow(target_agent="google_ads")
    monkeypatch.setattr(orchestrator._google_ads_agent.connector, "execute_action", boom)
    _restart()
    ids = [p["proposal_id"] for p in run["proposals"]]
    for pid in ids:
        assert _decide(pid).status_code == 200
    failed = get_proposal(ids[0])
    assert failed["status"] == "failed"
    assert "ad platform unavailable" in failed["execution_result"]["message"]


def test_second_approval_is_refused_and_repeat_telegram_tap_is_ignored():
    run = run_agent_workflow(target_agent="meta_ads")
    pid = run["proposals"][0]["proposal_id"]
    assert _decide(pid).status_code == 200
    assert _decide(pid).status_code == 400

    tap = {"callback_query": {"data": f"approve:{pid}", "from": {"username": "anand"}}}
    res = TestClient(main.app).post("/webhooks/telegram", json=tap)
    assert res.status_code == 200 and res.json()["ignored"] is True
