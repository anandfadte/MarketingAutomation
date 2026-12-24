"""Client portal approvals, scheduled report emails, automatic column migration, and the KPI alert sender."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from api.main import app
from core import report_schedule
from core.agency_config import set_agency_config
from core.reports import verify_report_share_token
from db.database import get_db, init_db, reset_engine
from db.models import AuditLogRecord, Customer, ProposalRecord

MONDAY = date(2026, 1, 5)


def _make_customer(admin: TestClient, name: str, username: str, **extra) -> int:
    cid = admin.post(
        "/customers", json={"name": name, "website_url": "https://x.example", "contact_email": f"{username}@client.test", **extra}
    ).json()["customer"]["id"]
    res = admin.put(f"/customers/{cid}/portal-credentials", json={"username": username, "password": "Passw0rd!!", "enabled": True})
    assert res.status_code == 200
    return cid


def _portal_client(username: str) -> TestClient:
    client = TestClient(app)
    assert client.post("/portal/auth/login", json={"username": username, "password": "Passw0rd!!"}).status_code == 200
    return client


def _add_proposal(customer_id: int, title: str = "Optimize pricing page title") -> str:
    with get_db() as db:
        rec = ProposalRecord(
            customer_id=customer_id,
            thread_id=f"thread-{title}",
            agent_name="seo_visibility",
            channel="seo",
            action_type="onpage_update",
            title=title,
            summary="Tighter title for better CTR.",
            rationale="Ranking at position 9 with low CTR.",
            before_state={"title": "Pricing"},
            after_state={"title": "Pricing — Plans from $29/mo"},
            status="pending",
        )
        db.add(rec)
        db.flush()
        return rec.proposal_id


# ── Approvals ─────────────────────────────────────────────────────────────

def test_client_cannot_decide_until_agency_enables_approvals():
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    pid = _add_proposal(cid)
    portal = _portal_client("acme")

    listed = portal.get("/portal/api/proposals").json()
    assert listed[0]["can_decide"] is False
    assert listed[0]["changes"] == [{"field": "Title", "before": "Pricing", "after": "Pricing — Plans from $29/mo"}]

    res = portal.post(f"/portal/api/proposals/{pid}/decide", json={"decision": "approve"})
    assert res.status_code == 403
    with get_db() as db:
        assert db.get(ProposalRecord, pid).status == "pending"


def test_client_approves_and_rejects_with_audit_trail_and_no_double_decision():
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    admin.put(f"/customers/{cid}/settings", json={"portal_can_approve": True})
    p1, p2 = _add_proposal(cid, "First"), _add_proposal(cid, "Second")
    portal = _portal_client("acme")

    assert portal.get("/portal/api/overview").json()["can_approve"] is True
    assert all(p["can_decide"] for p in portal.get("/portal/api/proposals").json())

    ok = portal.post(f"/portal/api/proposals/{p1}/decide", json={"decision": "approve", "notes": "Looks good"})
    # No workflow is waiting on these rows (as after a restart), so approval carries the change out at once.
    # WordPress is not connected, hence "apply by hand".
    assert ok.status_code == 200 and ok.json()["status"] == "approved_manual"
    rej = portal.post(f"/portal/api/proposals/{p2}/decide", json={"decision": "reject", "notes": "Off brand"})
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"

    again = portal.post(f"/portal/api/proposals/{p1}/decide", json={"decision": "reject"})
    assert again.status_code == 409

    with get_db() as db:
        rec = db.get(ProposalRecord, p1)
        assert rec.decided_by == "client:acme" and rec.decision_notes == "Looks good"
        events = {e.event_type for e in db.query(AuditLogRecord).filter(AuditLogRecord.customer_id == cid)}
    assert {"proposal_approved", "proposal_rejected"} <= events

    after = {p["id"]: p for p in portal.get("/portal/api/proposals").json()}
    assert after[p1]["decided_by"] == "You" and not after[p1]["can_decide"]


def test_client_cannot_touch_another_customers_proposal_or_use_without_session():
    admin = TestClient(app)
    a = _make_customer(admin, "Acme", "acme")
    b = _make_customer(admin, "Bravo", "bravo")
    admin.put(f"/customers/{a}/settings", json={"portal_can_approve": True})
    admin.put(f"/customers/{b}/settings", json={"portal_can_approve": True})
    bravo_proposal = _add_proposal(b)

    acme = _portal_client("acme")
    assert acme.post(f"/portal/api/proposals/{bravo_proposal}/decide", json={"decision": "approve"}).status_code == 404
    assert all(p["id"] != bravo_proposal for p in acme.get("/portal/api/proposals").json())

    anon = TestClient(app)
    assert anon.post(f"/portal/api/proposals/{bravo_proposal}/decide", json={"decision": "approve"}).status_code == 401
    with get_db() as db:
        assert db.get(ProposalRecord, bravo_proposal).status == "pending"


def test_decision_value_is_validated():
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    admin.put(f"/customers/{cid}/settings", json={"portal_can_approve": True})
    pid = _add_proposal(cid)
    portal = _portal_client("acme")
    assert portal.post(f"/portal/api/proposals/{pid}/decide", json={"decision": "edit"}).status_code == 422


# ── Portal reports ────────────────────────────────────────────────────────

def test_portal_report_summary_and_page_are_session_scoped():
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme Report Co", "acme")
    portal = _portal_client("acme")

    summary = portal.get("/portal/api/report-summary", params={"period": "30d"}).json()
    assert summary["period"]["key"] == "30d"
    assert summary["email_schedule"] == "off"
    assert portal.get("/portal/api/report-summary", params={"period": "forever"}).status_code == 400

    page = portal.get("/portal/report", params={"period": "7d"})
    assert page.status_code == 200 and "Acme Report Co" in page.text

    anon = TestClient(app)
    assert anon.get("/portal/api/report-summary").status_code == 401
    redirect = anon.get("/portal/report", follow_redirects=False)
    assert redirect.status_code == 302 and redirect.headers["location"] == "/portal/login"


# ── Report scheduling ─────────────────────────────────────────────────────

def test_report_windows():
    assert report_schedule.report_window("7d", MONDAY) == ("2025-12-30", "2026-01-05")
    assert report_schedule.report_window("prev_week", MONDAY) == ("2025-12-29", "2026-01-04")
    assert report_schedule.report_window("last_month", MONDAY) == ("2025-12-01", "2025-12-31")
    assert report_schedule.report_window("last_month", date(2026, 3, 1)) == ("2026-02-01", "2026-02-28")
    with pytest.raises(ValueError):
        report_schedule.report_window("decade")


def _at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 8, tzinfo=timezone.utc)


def test_due_rules_weekly_and_monthly():
    assert MONDAY.weekday() == 0
    due = report_schedule.is_due
    assert due("weekly", MONDAY, None)
    assert not due("weekly", MONDAY + timedelta(days=1), None)
    assert not due("weekly", MONDAY, _at(MONDAY))                       # already sent today
    assert not due("weekly", MONDAY + timedelta(days=7), _at(MONDAY + timedelta(days=4)))  # sent 3 days earlier
    assert due("weekly", MONDAY + timedelta(days=7), _at(MONDAY))
    assert due("weekly", MONDAY + timedelta(days=11), _at(MONDAY + timedelta(days=2)))     # missed Monday, catch up
    assert due("monthly", date(2026, 2, 1), None)
    assert not due("monthly", date(2026, 2, 2), None)
    assert not due("monthly", date(2026, 2, 1), _at(date(2026, 1, 20)))
    assert due("monthly", date(2026, 2, 1), _at(date(2026, 1, 1)))
    assert due("monthly", date(2026, 3, 5), _at(date(2026, 1, 31)))    # missed the 1st, catch up


@pytest.fixture
def sent(monkeypatch):
    """Capture outgoing report emails instead of using SMTP."""
    box: list[dict] = []

    def fake(to_email, subject, html_body, text_body, to_name=""):
        box.append({"to": to_email, "subject": subject, "html": html_body, "text": text_body})
        return {"ok": True, "error": None}

    monkeypatch.setattr(report_schedule, "send_html_email", fake)
    return box


def test_scheduled_report_sends_once_with_links_and_escaped_content(sent):
    set_agency_config("app_base_url", "https://app.example.test")
    admin = TestClient(app)
    cid = _make_customer(admin, "<img src=x onerror=alert(1)> Co", "acme")
    admin.put(f"/customers/{cid}/settings", json={"report_schedule": "weekly", "portal_can_approve": True})
    _add_proposal(cid, "Fix <script>alert(1)</script> title")

    results = report_schedule.run_scheduled_reports(today=MONDAY)
    assert [r["ok"] for r in results] == [True]
    assert len(sent) == 1 and sent[0]["to"] == "acme@client.test"
    body = sent[0]["html"]
    assert "<img src=x" not in body and "<script>alert(1)" not in body
    assert "&lt;img src=x" in body
    assert "1 proposal awaiting your approval" in body
    assert "https://app.example.test/portal/login" in body

    token = body.split("/reports/shared?token=")[1].split('"')[0]
    payload = verify_report_share_token(token)
    assert payload["cid"] == cid and payload["sd"] == "2025-12-29" and payload["ed"] == "2026-01-04"

    with get_db() as db:
        assert db.get(Customer, cid).last_report_sent_at is not None
        assert db.query(AuditLogRecord).filter_by(customer_id=cid, event_type="client_report_emailed").count() == 1

    assert report_schedule.run_scheduled_reports(today=MONDAY) == []                    # same day: no duplicate
    assert report_schedule.run_scheduled_reports(today=MONDAY + timedelta(days=1)) == []  # not a due day


def test_failed_send_keeps_report_due_and_missing_email_is_reported(monkeypatch):
    monkeypatch.setattr(report_schedule, "send_html_email", lambda *a, **k: {"ok": False, "error": "smtp down"})
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    no_email = _make_customer(admin, "NoMail", "nomail")
    admin.put(f"/customers/{cid}/settings", json={"report_schedule": "weekly"})
    admin.put(f"/customers/{no_email}/settings", json={"report_schedule": "weekly", "contact_email": ""})

    results = {r["customer_id"]: r for r in report_schedule.run_scheduled_reports(today=MONDAY)}
    assert results[cid]["ok"] is False and results[cid]["error"] == "smtp down"
    assert "contact_email" in results[no_email]["error"]
    with get_db() as db:
        assert db.get(Customer, cid).last_report_sent_at is None


def test_schedule_off_and_paused_customers_are_skipped(sent):
    admin = TestClient(app)
    off = _make_customer(admin, "Off", "off")
    paused = _make_customer(admin, "Paused", "paused")
    admin.put(f"/customers/{paused}/settings", json={"report_schedule": "weekly", "status": "paused"})
    assert report_schedule.run_scheduled_reports(today=MONDAY) == []
    assert sent == [] and off


def test_manual_send_now_does_not_touch_schedule(sent):
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    res = admin.post(f"/customers/{cid}/report/send-scheduled-now", json={"kind": "monthly"})
    assert res.status_code == 200 and res.json()["to"] == "acme@client.test"
    assert "Monthly marketing report" in sent[0]["subject"]
    with get_db() as db:
        assert db.get(Customer, cid).last_report_sent_at is None
    assert admin.post("/customers/9999/report/send-scheduled-now", json={}).status_code == 404


def test_invalid_schedule_rejected():
    admin = TestClient(app)
    cid = _make_customer(admin, "Acme", "acme")
    assert admin.put(f"/customers/{cid}/settings", json={"report_schedule": "daily"}).status_code == 422


# ── Schema auto-migration ─────────────────────────────────────────────────

def test_init_db_adds_missing_columns_to_an_older_database(tmp_path):
    db_url = f"sqlite:///{(tmp_path / 'legacy.sqlite').as_posix()}"
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, website_url VARCHAR(512), "
            "industry VARCHAR(255), status VARCHAR(32), contact_email VARCHAR(255), contact_name VARCHAR(255), "
            "created_at DATETIME, updated_at DATETIME)"
        ))
        conn.execute(text("INSERT INTO customers (id, name, status) VALUES (7, 'Legacy Co', 'active')"))
    engine.dispose()

    reset_engine(db_url)
    init_db()
    init_db()  # idempotent

    cols = {c["name"] for c in inspect(create_engine(db_url)).get_columns("customers")}
    assert {"portal_can_approve", "report_schedule", "last_report_sent_at", "alert_health_min", "portal_enabled"} <= cols
    with get_db() as db:
        legacy = db.get(Customer, 7)
        assert legacy.name == "Legacy Co" and not legacy.portal_can_approve
        assert (legacy.report_schedule or "off") == "off"


# ── KPI alerts (regression: sender and config helper did not exist) ───────

def _alert_customer(admin: TestClient) -> int:
    cid = admin.post("/customers", json={"name": "Alerty_Co", "website_url": "https://a.example"}).json()["customer"]["id"]
    admin.put(f"/customers/{cid}/settings", json={"alert_pending_max": 0})
    _add_proposal(cid)
    return cid


def test_alert_is_sent_and_cooldown_starts(monkeypatch):
    messages: list[str] = []
    monkeypatch.setattr("connectors.telegram.send_telegram_message", lambda text, parse_mode=None: messages.append(text) or 1)
    admin = TestClient(app)
    cid = _alert_customer(admin)

    first = admin.post(f"/customers/{cid}/alerts/check").json()
    assert first["alerts_sent"] == 1 and "Pending Proposals" in first["breaches"][0]
    assert r"Alerty\_Co" in messages[0]

    second = admin.post(f"/customers/{cid}/alerts/check").json()
    assert second.get("skipped") == "cooldown" and len(messages) == 1


def test_alert_not_marked_sent_when_telegram_unconfigured():
    admin = TestClient(app)
    cid = _alert_customer(admin)
    res = admin.post(f"/customers/{cid}/alerts/check").json()
    assert res["alerts_sent"] == 0 and "not configured" in res["error"]
    with get_db() as db:
        assert db.get(Customer, cid).last_alert_sent_at is None
