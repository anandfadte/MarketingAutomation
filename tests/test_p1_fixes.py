"""P1 backlog fixes: digest email, HubSpot key, portal session revocation, pause, client-facing honesty."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agents.review_reply_agent import handle_telegram_callback, review_reply_on_hold
from api import main
from connectors import email_sender
from connectors.hubspot import HubSpotConnector
from core.approval import get_proposal
from db.database import get_db
from db.models import CustomerIntegration, ProposalRecord, ReviewReplyProposal, RunHistoryRecord

PASSWORD = "Passw0rd!!"


def _capture_digest_email(monkeypatch) -> list[dict]:
    sent: list[dict] = []
    monkeypatch.setattr(email_sender, "send_digest_email", lambda **kw: sent.append(kw) or {"ok": True})
    return sent


def _set_portal(admin: TestClient, *, enabled: bool = True, password: str = PASSWORD) -> None:
    body = {"username": "client1", "password": password, "enabled": enabled}
    assert admin.put("/customers/1/portal-credentials", json=body).status_code == 200


def _portal(password: str = PASSWORD) -> TestClient:
    client = TestClient(main.app)
    assert client.post("/portal/auth/login", json={"username": "client1", "password": password}).status_code == 200
    return client


def _add_proposal(title: str = "New pricing title", **extra) -> str:
    with get_db() as db:
        rec = ProposalRecord(
            customer_id=1, thread_id=f"thread-{title}", client_id="customer-1", agent_name="seo_visibility",
            channel="seo", action_type="onpage_update", title=title, summary="s", rationale="r",
            before_state={"title": "a"}, after_state={"title": "b"}, status="pending", **extra,
        )
        db.add(rec)
        db.flush()
        return rec.proposal_id


def _pause(admin: TestClient, status: str = "paused") -> None:
    assert admin.patch("/customers/1", json={"status": status}).status_code == 200


# ── B02: digest email ────────────────────────────────────────────────────

def test_digest_email_sends_the_latest_real_digest(monkeypatch):
    admin = TestClient(main.app)
    admin.put("/customers/1/settings", json={"contact_email": "c@client.test"})
    real = admin.post("/agents/seo-visibility/weekly-digest", json={"customer_id": 1}).json()
    demo = admin.post("/agents/google-ads/run", json={"customer_id": 1}).json()
    sent = _capture_digest_email(monkeypatch)

    res = admin.post("/customers/1/digest/send")
    assert res.status_code == 200, res.text
    assert res.json()["run_id"] == real["run_id"]
    assert "DEMO DATA" not in sent[0]["digest_markdown"]

    assert admin.post("/customers/1/digest/send", params={"run_id": demo["run_id"]}).status_code == 422
    assert len(sent) == 1


def test_digest_email_explains_why_it_cannot_send():
    admin = TestClient(main.app)
    assert admin.post("/customers/1/digest/send").status_code == 422  # no contact address
    admin.put("/customers/1/settings", json={"contact_email": "c@client.test"})
    admin.post("/agents/seo-visibility/weekly-digest", json={"customer_id": 1})
    res = admin.post("/customers/1/digest/send")
    assert res.status_code == 502 and "SMTP not configured" in res.json()["detail"]


# ── B03: HubSpot key ─────────────────────────────────────────────────────

def test_hubspot_key_is_saved_encrypted_and_used(monkeypatch):
    used: list[str] = []
    monkeypatch.setattr(HubSpotConnector, "get_deals_summary", lambda self: used.append(self.api_key) or {"open_deal_count": 4})
    monkeypatch.setattr(HubSpotConnector, "get_contacts_summary", lambda self: {"total_contacts": 9})
    admin = TestClient(main.app)

    saved = admin.put("/customers/1/settings", json={"hubspot_api_key": "pat-test-123"}).json()
    assert saved["hubspot_api_key_configured"] is True and "pat-test" not in saved["hubspot_api_key"]
    with get_db() as db:
        stored = db.query(CustomerIntegration).filter_by(customer_id=1).one().hubspot_api_key
    assert stored and "pat-test-123" not in stored

    snap = admin.get("/customers/1/hubspot").json()
    assert snap["configured"] is True and snap["open_deal_count"] == 4
    admin.post("/customers/1/kpis/snapshot")
    assert admin.get("/customers/1/kpis").json()["hubspot_open_deals"]["value"] == 4
    assert set(used) == {"pat-test-123"}


# ── B04: portal sessions ─────────────────────────────────────────────────

def test_switching_portal_access_off_ends_open_sessions():
    admin = TestClient(main.app)
    _set_portal(admin)
    portal = _portal()
    pid = _add_proposal()
    admin.put("/customers/1/settings", json={"portal_can_approve": True})

    _set_portal(admin, enabled=False)
    for path in ("/portal/api/overview", "/portal/api/proposals", "/portal/api/report-summary"):
        assert portal.get(path).status_code == 401, path
    assert portal.post(f"/portal/api/proposals/{pid}/decide", json={"decision": "approve"}).status_code == 401
    assert get_proposal(pid)["status"] == "pending"


def test_new_portal_password_signs_out_the_old_session():
    admin = TestClient(main.app)
    _set_portal(admin)
    old = _portal()
    _set_portal(admin, password="Another-Passw0rd")
    assert old.get("/portal/api/overview").status_code == 401
    assert _portal("Another-Passw0rd").get("/portal/api/overview").status_code == 200


# ── B05: pause ───────────────────────────────────────────────────────────

def test_paused_client_cannot_be_approved_anywhere_but_can_be_rejected():
    admin = TestClient(main.app)
    _set_portal(admin)
    admin.put("/customers/1/settings", json={"portal_can_approve": True})
    portal = _portal()
    pid, other = _add_proposal("one"), _add_proposal("two")
    _pause(admin)

    for decision in ("approve", "edit"):
        res = admin.post(f"/proposals/{pid}/decide", json={"decision": decision, "actor": "dashboard_user"})
        assert res.status_code == 409 and "paused" in res.json()["detail"]
    res = portal.post(f"/portal/api/proposals/{pid}/decide", json={"decision": "approve"})
    assert res.status_code == 409 and "account manager" in res.json()["detail"]
    tap = admin.post("/webhooks/telegram", json={"callback_query": {"data": f"approve:{pid}", "from": {"username": "a"}}})
    assert tap.status_code == 200 and tap.json()["paused"] is True
    assert get_proposal(pid)["status"] == "pending"

    assert admin.post(f"/proposals/{other}/decide", json={"decision": "reject", "actor": "a"}).status_code == 200
    _pause(admin, "active")
    assert admin.post(f"/proposals/{pid}/decide", json={"decision": "approve", "actor": "a"}).status_code == 200


def test_earlier_approval_is_not_published_once_the_client_is_paused():
    admin = TestClient(main.app)
    run = admin.post("/agents/content/run", json={"customer_id": 1}).json()
    first, second = (p["proposal_id"] for p in run["proposals"])
    res = admin.post(f"/proposals/{first}/decide", json={"decision": "approve", "actor": "a"}).json()
    assert res["resume_result"]["status"] == "partially_decided"

    _pause(admin)
    res = admin.post(f"/proposals/{second}/decide", json={"decision": "reject", "actor": "a"}).json()
    assert res["resume_result"]["status"] == "withheld_client_paused"
    assert get_proposal(first)["status"] == "failed"
    assert "paused" in get_proposal(first)["execution_result"]["message"]
    assert get_proposal(second)["status"] == "rejected"


def test_paused_client_review_reply_is_not_posted():
    admin = TestClient(main.app)
    with get_db() as db:
        reply = ReviewReplyProposal(
            customer_id=1, platform="google", review_id="r1", review_author="Sam", review_rating=2,
            review_text="slow", draft_reply="Sorry", status="pending",
        )
        db.add(reply)
        db.flush()
        rid = reply.id
    _pause(admin)

    assert review_reply_on_hold(f"rrp:approve:{rid}") is True
    assert review_reply_on_hold(f"rrp:reject:{rid}") is False
    assert handle_telegram_callback(f"rrp:approve:{rid}") is True
    with get_db() as db:
        assert db.get(ReviewReplyProposal, rid).status == "pending"


# ── B06: nothing invented reaches a client ───────────────────────────────

def test_digest_says_what_was_not_checked_and_has_no_mock_figures():
    digest = TestClient(main.app).post("/agents/seo-visibility/weekly-digest", json={"customer_id": 1}).json()["digest_markdown"]
    assert "MOCK" not in digest and "mention rate" not in digest
    assert "1. Technical Health (not checked)" in digest
    assert "2. Ranking Movements (not checked)" in digest
    assert "regressions detected" not in digest and "No content decay" not in digest
    assert "AI visibility tracking not yet connected" in digest


def test_demo_data_is_hidden_from_clients_but_not_from_the_agency():
    admin = TestClient(main.app)
    _set_portal(admin)
    admin.put("/customers/1/settings", json={"portal_can_approve": True})
    ads = admin.post("/agents/google-ads/run", json={"customer_id": 1}).json()
    admin.post("/agents/content/run", json={"customer_id": 1})
    admin.post("/agents/seo-visibility/weekly-digest", json={"customer_id": 1})
    with get_db() as db:  # a run stored before this fix still carries mock lines
        db.add(RunHistoryRecord(
            id="old-run", customer_id=1, thread_id="old-thread", agent_name="seo_visibility", task_type="weekly_digest",
            status="completed", digest_markdown="Kept line\n  - [MOCK] Perplexity: mention rate 24%",
        ))
    demo_id = ads["proposals"][0]["proposal_id"]
    portal = _portal()

    assert portal.get("/portal/api/proposals").json() == []
    assert portal.get("/portal/api/overview").json()["pending_proposals"] == 0
    assert portal.post(f"/portal/api/proposals/{demo_id}/decide", json={"decision": "approve"}).status_code == 404
    for text in (
        admin.get("/customers/1/report").text,
        admin.get("/reports/client", params={"customer_id": 1}).text,
        portal.get("/portal/report").text,
    ):
        assert "DEMO DATA]" not in text and "[MOCK]" not in text and "mention rate" not in text
    assert "Kept line" in admin.get("/customers/1/report").text
    assert demo_id in {p["proposal_id"] for p in admin.get("/proposals", params={"customer_id": 1}).json()}


def test_settings_page_save_does_not_assume_every_secret_has_an_input():
    """The Google secrets come from the Connect button, so Save must skip a missing box instead of crashing."""
    page = (Path(main.__file__).parent / "settings.html").read_text(encoding="utf-8")
    assert "document.getElementById(`f-${sf}`).value" not in page
