"""Post-MVP features: instant audit, brand guardrails, action center, value ledger, AI visibility."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import app
from core import ai_visibility, brand
from core.approval import (
    GuardrailBlocked,
    get_proposal,
    mark_proposal_executed,
    persist_proposal,
    record_decision,
)
from core.impact import build_ledger
from core.site_audit import AuditError, run_audit
from core.state import Proposal, ProposalStatus

PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731 - stand-in for DNS in tests

HOME = """<html lang="en"><head><title>Acme Clinic software for small practices</title>
<meta name="viewport" content="width=device-width"><meta name="description" content="Acme helps small clinics book patients, send reminders and get paid on time every week.">
<script type="application/ld+json">{"@type":"Organization","name":"Acme"}</script></head>
<body><h1>Acme</h1><p>""" + "word " * 300 + """</p><a href="/about">About</a><a href="/gone">Old</a>
<a href="/contact">Contact</a><img src="a.png"></body></html>"""


def _site(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    html = {"content-type": "text/html"}
    if path == "/":
        return httpx.Response(200, text=HOME, headers=html)
    if path in ("/about", "/contact"):
        return httpx.Response(200, text="<html><head><title>x</title></head><body>thin</body></html>", headers=html)
    if path == "/robots.txt":
        return httpx.Response(200, text="User-agent: GPTBot\nDisallow: /\n")
    return httpx.Response(404, text="missing")


def _audit():
    return run_audit("acme.example", transport=httpx.MockTransport(_site), resolver=PUBLIC)


def _proposal(customer_id=1, after=None, action="onpage_update", mock=False, **extra) -> Proposal:
    p = Proposal(customer_id=customer_id, thread_id=f"t-{customer_id}-{action}", client_id=f"customer-{customer_id}",
                 agent_name="seo_visibility_agent", channel="seo", action_type=action, title="Update the home page",
                 summary="s", after_state=after or {"title_tag": "Clinic software"}, payload=extra.pop("payload", {}),
                 mock=mock, **extra)
    return persist_proposal(p)


def test_audit_scores_a_site_and_names_the_problems():
    result = _audit()
    checks = {c["id"]: c for c in result["checks"]}
    assert 0 < result["score"] < 100
    assert checks["ai_crawlers"]["status"] == "warn" and "GPTBot" in checks["ai_crawlers"]["detail"]
    assert checks["broken"]["pages"] == ["https://acme.example/gone (404)"]
    assert checks["sitemap"]["status"] == "fail" and checks["schema"]["status"] == "pass"
    assert checks["thin"]["status"] != "pass" and len(result["pages_checked"]) == 3


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"])
def test_audit_refuses_addresses_inside_the_network(address):
    with pytest.raises(AuditError):
        run_audit("internal.example", transport=httpx.MockTransport(_site), resolver=lambda h: [address])


def test_audit_refuses_a_redirect_into_the_network():
    def redirect(request):
        return httpx.Response(302, headers={"location": "http://inside.example/"})

    with pytest.raises(AuditError):
        run_audit("acme.example", transport=httpx.MockTransport(redirect),
                  resolver=lambda h: ["10.0.0.1"] if h == "inside.example" else ["93.184.216.34"])


def test_audit_connects_to_the_address_it_checked():
    seen = []

    def record(request):
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return _site(request)

    run_audit("https://acme.example", transport=httpx.MockTransport(record), resolver=PUBLIC)
    assert seen and set(seen) == {("93.184.216.34", "acme.example", "acme.example")}


def test_audit_report_escapes_page_content_and_can_add_the_client(monkeypatch):
    result = _audit()
    result["domain"] = "<script>alert(1)</script>"
    monkeypatch.setattr("api.features.run_audit", lambda url: result)
    with TestClient(app) as client:
        audit = client.post("/api/audits", json={"url": "acme.example"}).json()
        report = client.get(f"/audit/report/{audit['id']}").text
        assert "<script>alert(1)</script>" not in report and "Fix these first" in report
        assert client.post(f"/api/audits/{audit['id']}/onboard").status_code == 200
        assert client.post(f"/api/audits/{audit['id']}/onboard").status_code == 409


def test_guardrails_stop_approval_until_the_text_is_fixed():
    brand.save_profile(1, {"banned_phrases": ["revolutionary"], "competitor_names": ["Rivalsoft"]})
    p = _proposal(after={"title_tag": "Guaranteed revolutionary results, better than Rivalsoft"})
    with TestClient(app) as client:
        listed = client.get("/proposals?customer_id=1").json()[0]
        assert listed["guardrail"]["status"] == "blocked"
        res = client.post(f"/proposals/{p.proposal_id}/decide", json={"decision": "approve", "actor": "a"})
        assert res.status_code == 409 and "revolutionary" in res.json()["detail"]
    assert get_proposal(p.proposal_id)["status"] == "pending"
    assert build_ledger(customer_id=1)["totals"]["stopped_by_guardrails"] == 1
    fixed = record_decision(proposal_id=p.proposal_id, decision="edit", edited_after_state={"title_tag": "Clinic software"})
    assert fixed["status"] == "approved"


def test_guardrails_allow_rejecting_and_ignore_settings_fields():
    p = _proposal(after={"url": "https://x.test/guaranteed", "daily_budget_usd": 10})
    assert brand.check_draft(1, p.after_state)["status"] == "pass"
    bad = _proposal(after={"reply_text": "100% guaranteed"}, action="review_reply")
    with pytest.raises(GuardrailBlocked):
        record_decision(proposal_id=bad.proposal_id, decision="approve")
    assert record_decision(proposal_id=bad.proposal_id, decision="reject")["status"] == "rejected"


def test_edited_reply_is_the_text_that_gets_published():
    p = _proposal(after={"review_reply": "Old text"}, action="review_reply", payload={"reply_text": "Old text"})
    saved = record_decision(proposal_id=p.proposal_id, decision="edit", edited_after_state={"review_reply": "New text"})
    assert saved["payload"]["reply_text"] == "New text"


def test_action_center_orders_work_and_marks_manual_changes_done():
    brand.save_profile(1, {"banned_phrases": ["cheap"]})
    ready = _proposal()
    blocked = _proposal(after={"title_tag": "Cheap software"}, action="llms_txt_publish")
    manual = _proposal(action="other_change")
    mark_proposal_executed(proposal_id=manual.proposal_id, status=ProposalStatus.APPROVED_MANUAL, execution_result={})
    with TestClient(app) as client:
        items = client.get("/api/actions").json()["items"]
        by_id = {i["proposal_id"]: i for i in items if i["proposal_id"]}
        assert by_id[blocked.proposal_id]["severity"] == "high" and not by_id[blocked.proposal_id]["can_bulk"]
        assert by_id[ready.proposal_id]["can_bulk"] and by_id[manual.proposal_id]["kind"] == "manual"
        assert items[0]["severity"] == "high"
        assert client.post(f"/proposals/{ready.proposal_id}/mark-applied").status_code == 409
        assert client.post(f"/proposals/{manual.proposal_id}/mark-applied").status_code == 200
    assert get_proposal(manual.proposal_id)["status"] == "executed"


def test_ledger_counts_approved_work_only_and_never_demo_data():
    done = _proposal()
    record_decision(proposal_id=done.proposal_id, decision="approve", actor="asha")
    demo = _proposal(action="social_post_draft", mock=True, after={"social_post": "hi"})
    record_decision(proposal_id=demo.proposal_id, decision="approve")
    _proposal(action="llms_txt_publish")  # still waiting
    with TestClient(app) as client:
        client.put("/api/impact/assumptions", json={"minutes": {"onpage_update": 60}, "hourly_rate": 1000})
        ledger = client.get("/api/impact?customer_id=1").json()
    assert ledger["totals"]["approved"] == 1 and ledger["totals"]["drafted"] == 2
    assert ledger["hours_saved_estimate"] == 1.0 and ledger["value_estimate"] == 1000


def test_visibility_reads_mentions_order_and_competitors():
    brand.save_profile(1, {"brand_names": ["Acme"], "competitor_names": ["Rivalsoft", "Otherco"]})
    result = ai_visibility.analyse("Try Rivalsoft first, then Acme (acme.test).", ["Acme"], "acme.test", ["Rivalsoft", "Otherco"])
    assert result == {"mentioned": True, "cited": True, "position": 2, "competitors": ["Rivalsoft"]}
    assert not ai_visibility.analyse("Acmeville is nice", ["Acme"], "acme.test", [])["mentioned"]


def test_visibility_tracks_answers_and_reports_share_of_voice(monkeypatch):
    brand.save_profile(1, {"brand_names": ["Acme"], "competitor_names": ["Rivalsoft"]})
    with TestClient(app) as client:
        assert client.post("/api/customers/1/visibility/run").status_code == 422  # no key configured
        client.post("/api/customers/1/visibility/prompts", json={"text": "Best clinic software?"})
        paste = {"prompt": "Best clinic software?", "engine": "ChatGPT", "answer": "Rivalsoft is popular."}
        assert client.post("/api/customers/1/visibility/paste", json=paste).json()["mentioned"] is False
    engine = {"id": "openai", "label": "OpenAI API", "model": "m"}
    monkeypatch.setattr(ai_visibility, "configured_engines", lambda: [engine])
    assert ai_visibility.run_tracking(1, ask=lambda e, p: "Acme and Rivalsoft both work.")["answered"] == 1
    s = ai_visibility.summary(1)
    assert s["answers_counted"] == 2 and s["mention_rate"] == 50 and s["share_of_voice"] == 33


def test_portal_shows_value_without_staff_names_or_rates():
    record_decision(proposal_id=_proposal().proposal_id, decision="approve", actor="asha")
    with TestClient(app) as client:
        client.put("/customers/1/portal-credentials", json={"username": "c", "password": "Local-Test-Only-1", "enabled": True})
        assert client.get("/portal/api/value").status_code == 401
        client.post("/portal/auth/login", json={"username": "c", "password": "Local-Test-Only-1"})
        body = client.get("/portal/api/value").json()
    assert body["totals"]["approved"] == 1
    assert "asha" not in str(body) and "hourly_rate" not in str(body)


def test_feature_pages_need_a_login_and_load(monkeypatch):
    with TestClient(app) as client:
        for path in ("/audit", "/actions", "/brand", "/impact", "/visibility"):
            assert "features.js" in client.get(path).text
        monkeypatch.setenv("AUTH_ENABLED", "true")
        from core.config import get_settings
        get_settings.cache_clear()
        assert client.get("/api/actions").status_code == 401
        assert client.get("/audit", headers={"accept": "text/html"}, follow_redirects=False).status_code == 302
