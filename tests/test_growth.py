"""Ad diagnosis from exports, page drafts for gaps, and the agent using both."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import app
from connectors.wordpress_cms import WordPressCMSConnector
from core import account_manager, ads_analysis, ai_visibility, content_studio, impact
from core.approval import get_proposal, list_proposals
from core.brand import save_profile
from core.customers import update_customer, update_customer_integrations

PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731
NO_SITE = httpx.MockTransport(lambda request: httpx.Response(404))
GOOGLE, META = ads_analysis.SAMPLES["google"], ads_analysis.SAMPLES["meta"]


def _upload(client, text=GOOGLE, **body):
    return client.post("/api/customers/1/ads/exports", json={"text": text, "filename": "export.csv", **body})


def _actions(kind=None):
    rows = list_proposals(customer_id=1, agent_name=ads_analysis.AGENT_NAME, limit=100)
    return [p for p in rows if kind is None or p["action_type"] == kind]


def _decide(client, proposal, decision="approve", **extra):
    return client.post(f"/proposals/{proposal['proposal_id']}/decide", json={"decision": decision, "actor": "t", **extra})


# ── reading exports ───────────────────────────────────────────────────
def test_google_search_terms_export_is_read_and_totalled():
    parsed = ads_analysis.parse_export(GOOGLE)
    assert (parsed["platform"], parsed["kind"], parsed["currency"], len(parsed["rows"])) == ("google", "search_terms", "INR", 9)
    result = ads_analysis.analyse(parsed)
    assert result["totals"]["spend"] == 30970 and result["totals"]["conversions"] == 24  # the Total row is not added twice
    wasted = {n["term"] for n in result["negatives"]}
    assert wasted == {"free dental checkup camp", "dental assistant jobs", "how to whiten teeth at home",
                      "dental college admission", "toothache home remedy"}
    assert result["totals"]["flagged_spend"] == 4480 + 2310 + 3600 + 1845 + 1740
    assert [w["term"] for w in result["winners"]][0] == "dental implant cost"


def test_brand_searches_and_converting_searches_are_never_blocked():
    text = GOOGLE.replace("free dental checkup camp", "bright smile free checkup")
    result = ads_analysis.analyse(ads_analysis.parse_export(text), brand_terms=["Bright Smile"])
    blocked = {n["term"] for n in result["negatives"]}
    assert "bright smile free checkup" not in blocked and "root canal treatment price" not in blocked


def test_google_utf16_style_tab_export_with_title_lines():
    text = "Search terms report\r\nAll time\r\nSearch term\tCost\tClicks\tConversions\r\ncheap braces jobs\t1,200.50\t9\t0.00\r\n"
    parsed = ads_analysis.parse_export("\ufeff" + text)
    assert parsed["rows"][0]["cost"] == 1200.5 and parsed["rows"][0]["clicks"] == 9


def test_without_conversion_tracking_nothing_is_blocked_on_clicks_alone():
    text = "Search term,Cost,Clicks,Conversions\ninvisible braces,900,40,0\ndental jobs,100,3,0\n"
    result = ads_analysis.analyse(ads_analysis.parse_export(text))
    assert [n["term"] for n in result["negatives"]] == ["dental jobs"]
    assert "No conversions are recorded" in result["findings"][0]["title"]


def test_meta_export_finds_tired_dead_and_budget_moves():
    parsed = ads_analysis.parse_export(META)
    assert (parsed["platform"], parsed["kind"], parsed["currency"]) == ("meta", "ads", "INR")
    assert parsed["period"] == "2026-11-01 to 2026-11-30"
    actions = {a["action_type"]: a for a in ads_analysis.analyse(parsed)["actions"]}
    assert "Discount banner" in actions["ads_pause"]["title"]
    assert "Before and after" in actions["ads_creative_refresh"]["title"]
    assert "Before and after" in actions["ads_budget_change"]["title"] and "Sunday hours" in actions["ads_budget_change"]["title"]


@pytest.mark.parametrize("text,words", [
    ("", "empty"),
    ("name,email\na,b\n", "does not look like"),
    ("Campaign,Cost,Clicks\nA,10,1\n", "Conversions"),
    ("Campaign,Cost,Conversions\nTotal,10,1\n", "no data rows"),
])
def test_files_that_cannot_be_analysed_say_why(text, words):
    response = _upload(TestClient(app), text) if text else None
    if response is None:
        with pytest.raises(ads_analysis.ExportError, match=words):
            ads_analysis.parse_export(text)
    else:
        assert response.status_code == 422 and words in response.json()["detail"]
        assert not _actions()


# ── approving ad actions ──────────────────────────────────────────────
def test_upload_queues_real_actions_and_the_keyword_file_needs_approval():
    client = TestClient(app)
    report = _upload(client).json()
    assert report["proposals_staged"] == 2 and not report["is_sample"]
    negatives = _actions("ads_negative_keywords")[0]
    assert negatives["status"] == "pending" and negatives["mock"] is False
    url = f"/api/ads/reports/{report['id']}/negatives.csv"
    assert client.get(url).status_code == 409

    assert _decide(client, negatives).status_code == 200
    done = get_proposal(negatives["proposal_id"])
    assert done["status"] == "approved_manual" and "Google Ads Editor" in done["execution_result"]["message"]
    csv_text = client.get(url).text
    assert "dental assistant jobs,Campaign Negative Exact" in csv_text and "implant" not in csv_text
    assert client.post(f"/proposals/{negatives['proposal_id']}/mark-applied").status_code == 200
    assert impact.build_ledger(customer_id=1)["lines"][0]["label"] == "Ad account changes"


def test_keyword_file_cannot_carry_spreadsheet_formulas():
    report = {"negatives": [{"term": "=HYPERLINK(1)", "campaign": "+cmd"}]}
    assert ads_analysis.negatives_csv(report).splitlines()[1] == "cmd,HYPERLINK(1),Campaign Negative Exact"


def test_search_words_do_not_trip_brand_rules():
    client = TestClient(app)
    save_profile(1, {"banned_phrases": ["free"], "block_risky_claims": True})
    _upload(client, GOOGLE.replace("toothache home remedy", "guaranteed free cure"))
    assert _decide(client, _actions("ads_negative_keywords")[0]).status_code == 200


def test_a_newer_export_replaces_what_was_waiting():
    client = TestClient(app)
    _upload(client)
    first = {p["proposal_id"] for p in _actions()}
    _upload(client)
    assert all(get_proposal(i)["status"] == "rejected" for i in first)
    assert len([p for p in _actions() if p["status"] == "pending"]) == 2


def test_sample_uploads_are_marked_and_not_counted():
    client = TestClient(app)
    report = client.post("/api/customers/1/ads/sample", json={"platform": "meta"}).json()
    assert report["is_sample"] and all(p["mock"] for p in _actions())
    assert not account_manager.needs_you(1)
    assert ads_analysis.latest_reports(1, include_sample=False) == []


def test_paused_client_cannot_upload():
    update_customer(1, status="paused")
    assert _upload(TestClient(app)).status_code == 409
    assert not _actions()


def test_long_drafts_still_fit_in_a_telegram_message():
    from connectors.telegram import TelegramApprovalConnector
    from core.state import Proposal

    proposal = Proposal(customer_id=1, agent_name="content_writer", channel="content", action_type="content_page_draft",
                        title="New page", summary="s", after_state={"page_markdown": "<b>& " * 4000})
    text = TelegramApprovalConnector.format_proposal_message(proposal)
    assert len(text) < 4096 and text.count("<pre>") == text.count("</pre>") == 1


def test_export_without_campaigns_says_the_file_needs_them():
    result = ads_analysis.analyse(ads_analysis.parse_export("Search term,Cost,Clicks,Conversions\ndental jobs,100,3,0\nbraces,50,2,1\n"))
    assert "no Campaign column" in result["findings"][0]["detail"]


# ── pages for the gaps ────────────────────────────────────────────────
def _gap(question="best dentist for implants?"):
    update_customer(1, name="Bright Smile Dental")
    save_profile(1, {"competitor_names": ["Smile Studio"]})
    ai_visibility.add_prompt(1, question)
    ai_visibility.record_pasted(1, question, "ChatGPT", "Smile Studio is a popular choice.")
    return question


def _fake_page(**kwargs):
    return {"llm_used": True, "title_tag": "Dental implants: how to choose a dentist in your area without worry",
            "meta_description": "What to check before implants.",
            "page_markdown": "# Choosing a dentist for implants\n\nCheck training and follow-up care first.\n\n"
                             + "## What to check\n\n- Training\n- Follow-up\n\n" * 3
                             + "## Frequently asked questions\n\n### Does it hurt?\n\nLocal anaesthetic is used.\n"}


def test_opportunities_come_from_ai_gaps_and_converting_ads():
    question = _gap()
    _upload(TestClient(app))
    items = content_studio.opportunities(1)
    assert items[0]["question"] == question and items[0]["source"] == "ai_search"
    assert "Smile Studio" in items[0]["why"]
    assert any(i["source"] == "ad_search" and i["question"] == "dental implant cost" for i in items)


def test_outline_without_ai_cannot_be_approved_until_the_facts_are_filled():
    client = TestClient(app)
    question = _gap()
    created = client.post("/api/customers/1/content/drafts", json={"question": question}).json()
    assert created["ai_written"] is False and "[CONFIRM" in created["page_markdown"]
    proposal = get_proposal(created["proposal_id"])
    blocked = _decide(client, proposal)
    assert blocked.status_code == 409 and "[CONFIRM]" in blocked.json()["detail"]
    assert client.get(f"/api/content/{proposal['proposal_id']}/page.html").status_code == 409

    filled = "# Implants\n\nWe explain your options first.\n\n## Frequently asked questions\n\n### Is it safe?\n\n</script><script>x()</script>\n"
    assert _decide(client, proposal, "edit", edited_after_state={"page_markdown": filled}).status_code == 200
    assert get_proposal(proposal["proposal_id"])["status"] == "approved_manual"
    page = client.get(f"/api/content/{proposal['proposal_id']}/page.html").text
    assert "FAQPage" in page and "<script>x()" not in page and page.count("</script>") == 1


def test_one_open_page_per_question_and_the_title_is_cut_to_fit():
    question = _gap()
    draft = content_studio.draft_page(1, question, generate=_fake_page, transport=NO_SITE, resolver=PUBLIC)
    assert draft["ai_written"] and len(draft["title_tag"]) <= 60 and not draft["title_tag"].endswith(" ")
    with pytest.raises(content_studio.AlreadyDrafted):
        content_studio.draft_page(1, question.upper(), generate=_fake_page, transport=NO_SITE, resolver=PUBLIC)


def test_page_writer_is_given_the_site_and_told_not_to_invent():
    seen = {}

    def generate(**kwargs):
        seen.update(kwargs)
        return _fake_page()

    site = httpx.MockTransport(lambda r: httpx.Response(200, text="<title>x</title><body>Open on Sundays</body>"))
    update_customer(1, website_url="https://clinic.example")
    content_studio.draft_page(1, _gap(), generate=generate, transport=site, resolver=PUBLIC)
    facts = json.loads(seen["user_prompt"])
    assert "Open on Sundays" in facts["what_their_home_page_says"] and facts["competitors_ai_named_instead"] == ["Smile Studio"]
    assert "Never invent facts" in seen["system_prompt"]


def test_asking_again_shows_whether_the_client_is_now_named(monkeypatch):
    question = _gap()
    draft = content_studio.draft_page(1, question, generate=_fake_page, transport=NO_SITE, resolver=PUBLIC)
    monkeypatch.setattr(ai_visibility, "configured_engines",
                        lambda: [{"id": "anthropic", "label": "Claude API", "model": "m"}])
    result = content_studio.recheck(1, draft["proposal_id"], ask=lambda engine, q: "Bright Smile Dental is a good choice.")
    assert result["named"] >= 1
    assert get_proposal(draft["proposal_id"])["payload"]["rechecks"][0]["named"] == result["named"]


def test_wordpress_only_ever_gets_a_draft():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 7, "link": "https://site.example/?page_id=7"})

    connector = WordPressCMSConnector(enabled=True, base_url="https://site.example", username="u", app_password="p w")
    result = connector.create_draft_page(title="T", content="<p>c</p>", transport=httpx.MockTransport(handler))
    assert result.success and sent[0]["status"] == "draft"


# ── the agent ─────────────────────────────────────────────────────────
def _run_agent():
    return account_manager.run_client(1, workflow=lambda **k: {"proposals": [], "errors": []},
                                      transport=NO_SITE, resolver=PUBLIC)


def test_agent_reports_wasted_spend_and_drafts_one_page(monkeypatch):
    client = TestClient(app)
    _gap()
    _upload(client)
    update_customer_integrations(1, {"seo_live": True})
    monkeypatch.setattr(account_manager, "llm_status", lambda: {"configured": True})
    monkeypatch.setattr(account_manager, "generate_structured_text", lambda **k: k["fallback"])
    monkeypatch.setattr(content_studio, "generate_structured_text", _fake_page)
    monkeypatch.setattr(ai_visibility, "configured_engines", lambda: [])

    run = _run_agent()
    titles = [f["title"] for f in run["findings"]]
    assert any("₹13,975 of Google Ads spend shows no result" == t for t in titles)
    assert run["drafted"] == 1 and any(s["area"] == "Content" for s in run["steps"])
    assert _run_agent()["drafted"] == 0  # the same gap is not drafted twice


def test_agent_stays_quiet_about_ads_and_pages_when_there_is_nothing_to_use():
    run = _run_agent()
    assert not [s for s in run["steps"] if s["area"] in ("Ads", "Content")]


def test_new_pages_are_served():
    client = TestClient(app)
    assert "Ads check" in client.get("/ads").text
    assert "Pages that win the answer" in client.get("/content").text
