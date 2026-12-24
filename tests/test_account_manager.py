"""Account manager agent, web search for AI visibility, duplicate-draft protection and model settings."""

from __future__ import annotations

import functools
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import app
from core import account_manager, ai_visibility, llm
from core.approval import already_drafted, persist_proposal
from core.customers import create_customer, get_customer, update_customer, update_customer_integrations
from core.state import Proposal, ProposalStatus
from db.database import get_db
from db.models import ReviewReplyProposal

PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731 - stand-in for DNS in tests
NO_SITE = httpx.MockTransport(lambda request: httpx.Response(404))


def _quiet_workflow(**kwargs):
    return {"proposals": [], "errors": []}


def _run(customer_id=1, **options):
    options.setdefault("workflow", _quiet_workflow)
    return account_manager.run_client(customer_id, transport=NO_SITE, resolver=PUBLIC, **options)


def _proposal(action="onpage_update", url="https://example.com/pricing", status=ProposalStatus.PENDING, **payload):
    after = {"url": url, "title_tag": "Clinic software pricing"}
    return persist_proposal(Proposal(
        customer_id=1, thread_id="t-1", client_id="customer-1", agent_name="seo_visibility_agent", channel="seo",
        action_type=action, title=f"Update {url}", summary="s", after_state=after,
        payload={"url": url, **payload}, status=status, mock=False))


def _step(run, area):
    return [s for s in run["steps"] if s["area"] == area]


# ── model settings ────────────────────────────────────────────────────
@pytest.mark.parametrize("provider,chosen,expected", [
    ("openai", "", "gpt-6-luna"),
    ("anthropic", "gpt-4o-mini", "claude-sonnet-5-6"),  # left over from another provider
    ("anthropic", "claude-3-5-sonnet-latest", "claude-sonnet-5-6"),  # shut down
    ("gemini", "gemini-2.0-flash", "gemini-3.8-flash"),  # shut down
    ("anthropic", "claude-haiku-5-5", "claude-haiku-5-5"),
    ("openai", "gpt-4o-mini", "gpt-4o-mini"),  # still answers until its date
])
def test_model_choice(provider, chosen, expected):
    assert llm.resolve_model(provider, chosen) == expected


def test_retiring_model_is_announced():
    assert "14 January 2027" in llm.model_warning("openai", "gpt-4o-mini")
    assert llm.model_warning("anthropic", "claude-sonnet-5-6") == ""


def test_failed_ai_call_is_recorded_and_block_replies_are_read(monkeypatch):
    class Reply:
        content = [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": '{"summary": "ok"}'}]

    class Model:
        def invoke(self, messages):
            return Reply()

    monkeypatch.setattr(llm, "get_chat_model", lambda: Model())
    out = llm.generate_structured_text(system_prompt="s", user_prompt="u", fallback={"summary": ""})
    assert out == {"summary": "ok", "llm_used": True} and llm.last_ai_error() is None

    def broken():
        raise RuntimeError("model not found")

    monkeypatch.setattr(llm, "get_chat_model", broken)
    out = llm.generate_structured_text(system_prompt="s", user_prompt="u", fallback={"summary": "template"})
    assert out == {"summary": "template", "llm_used": False}
    assert "model not found" in llm.last_ai_error()["error"]
    llm.clear_ai_error()


# ── web search: real SDK clients, fake server ─────────────────────────
def _fake_server(monkeypatch, module, name, body, seen, http=httpx):
    def answer(request):
        seen.append(json.loads(request.content))
        return http.Response(200, json=body)

    client = http.Client(transport=http.MockTransport(answer))
    monkeypatch.setattr(module, name, functools.partial(getattr(module, name), http_client=client))


def test_claude_is_asked_with_web_search(monkeypatch):
    import anthropic

    http = pytest.importorskip("httpx2")  # newer Anthropic SDKs are built on it
    seen: list = []
    _fake_server(monkeypatch, anthropic, "Anthropic", {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
        "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [
            {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {"query": "q"}},
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": [
                {"type": "web_search_result", "url": "https://rival.example/", "title": "Rival",
                 "encrypted_content": "x"}]},
            {"type": "text", "text": "Try Rival", "citations": [
                {"type": "web_search_result_location", "url": "https://rival.example/top", "title": "Top tools",
                 "cited_text": "Rival", "encrypted_index": "y"}]},
            {"type": "text", "text": " or Acme."},
        ]}, seen, http=http)
    reply = ai_visibility._ask_anthropic("claude-sonnet-5-6", "test-key", "Best tool?")
    assert reply == {"answer": "Try Rival or Acme.", "searched": True,
                     "sources": [{"url": "https://rival.example/top", "title": "Top tools"}]}
    assert seen[0]["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]


def test_openai_is_asked_with_web_search(monkeypatch):
    import openai

    seen: list = []
    _fake_server(monkeypatch, openai, "OpenAI", {
        "id": "resp_1", "object": "response", "created_at": 1, "status": "completed", "model": "gpt-6-luna",
        "parallel_tool_calls": True, "tool_choice": "required", "tools": [],
        "output": [
            {"type": "web_search_call", "id": "ws_1", "status": "completed",
             "action": {"type": "search", "query": "q"}},
            {"type": "message", "id": "m_1", "status": "completed", "role": "assistant", "content": [
                {"type": "output_text", "text": "Try Acme.", "annotations": [
                    {"type": "url_citation", "url": "https://acme.example/", "title": "Acme",
                     "start_index": 0, "end_index": 3}]}]},
        ]}, seen)
    reply = ai_visibility._ask_openai("gpt-6-luna", "test-key", "Best tool?")
    assert reply == {"answer": "Try Acme.", "searched": True,
                     "sources": [{"url": "https://acme.example/", "title": "Acme"}]}
    assert seen[0]["tools"] == [{"type": "web_search"}] and seen[0]["tool_choice"] == "required"


def test_gemini_is_asked_with_google_search(monkeypatch):
    from google import genai
    from google.genai import types

    seen: dict = {}

    class Models:
        def generate_content(self, **kwargs):
            seen.update(kwargs)
            return types.GenerateContentResponse.model_validate({"candidates": [{
                "content": {"role": "model", "parts": [{"text": "Try Acme."}]},
                "grounding_metadata": {"web_search_queries": ["q"], "grounding_chunks": [
                    {"web": {"uri": "https://redirect.example/abc", "title": "acme.example"}}]}}]})

    monkeypatch.setattr(genai, "Client", lambda **kwargs: type("C", (), {"models": Models()})())
    reply = ai_visibility._ask_gemini("gemini-3.8-flash", "test-key", "Best tool?")
    assert reply["answer"] == "Try Acme." and reply["searched"]
    assert reply["sources"] == [{"url": "https://redirect.example/abc", "title": "acme.example"}]
    assert seen["config"].tools[0].google_search is not None


def test_a_cited_page_counts_even_when_the_name_is_not_in_the_answer():
    result = ai_visibility.analyse("Try Rival.", ["Acme"], "acme.example", ["Rival"],
                                   [{"url": "https://redirect.example/x", "title": "acme.example"}])
    assert result["cited"] and not result["mentioned"]


# ── one draft per page and per review ─────────────────────────────────
def test_open_and_recently_decided_targets_are_not_drafted_again():
    _proposal(url="https://example.com/a")
    _proposal(url="https://example.com/b", status=ProposalStatus.REJECTED)
    _proposal(url="https://example.com/c", status=ProposalStatus.FAILED)
    _proposal(action="review_reply", url="", review_id="r-1", status=ProposalStatus.REJECTED)
    with get_db() as db:
        db.add(ReviewReplyProposal(customer_id=1, platform="google", review_id="r-2", draft_reply="d",
                                   status="rejected"))
    taken = already_drafted(1)
    assert ("onpage_update", "https://example.com/a") in taken
    assert ("onpage_update", "https://example.com/b") in taken
    assert ("onpage_update", "https://example.com/c") not in taken  # failed: try again
    assert {("review_reply", "r-1"), ("review_reply", "r-2")} <= taken


def test_seo_agent_skips_a_page_that_already_has_a_draft():
    from agents.seo_visibility_agent import SEOVisibilityAgent

    gsc = {"current_queries": [{"page": "https://example.com/pricing", "query": "pricing", "impressions": 900,
                                "clicks": 9, "ctr": 0.01, "position": 6.0}]}
    agent = SEOVisibilityAgent()
    args = {"client_id": "c", "thread_id": "t", "gsc_data": gsc, "crawl_data": {}, "customer_id": 1}
    assert len(agent.draft_onpage_proposals(**args)) == 1
    _proposal()
    assert agent.draft_onpage_proposals(**args) == []


# ── the agent ─────────────────────────────────────────────────────────
def test_run_reports_what_it_could_not_check():
    run = _run()
    assert run["status"] == "completed" and run["drafted"] == 0
    assert _step(run, "Reviews")[0]["status"] == "skipped"
    assert any("Search Console is not connected" in s["message"] for s in _step(run, "SEO"))
    assert "Not fully checked" in run["summary"]
    assert not run["ai_used"] and "no AI key" in run["ai_note"]


def test_one_failing_step_does_not_stop_the_others():
    def broken(**kwargs):
        raise RuntimeError("site down")

    run = _run(workflow=broken)
    assert _step(run, "SEO")[0]["status"] == "failed"
    assert _step(run, "AI search") and run["status"] == "completed"


def test_rate_limited_page_speed_is_explained():
    error = ("https://example.com/: Client error '429 Too Many Requests' for url "
             "'https://www.googleapis.com/pagespeedonline/v5/runPagespeed'\nFor more information check: x")
    run = _run(workflow=lambda **k: {"proposals": [], "errors": [error]})
    failed = next(s for s in _step(run, "SEO") if s["status"] == "failed")
    assert failed["message"].startswith("Page speed was not checked") and "PageSpeed API key" in failed["message"]


def test_paused_client_is_not_touched():
    update_customer(1, status="paused")
    called: list = []
    run = _run(workflow=lambda **k: called.append(k))
    assert run["status"] == "skipped" and not called


def test_scheduled_run_respects_the_seo_switch():
    update_customer_integrations(1, {"seo_live": False})
    called: list = []
    run = _run(trigger="schedule", workflow=lambda **k: called.append(k) or {"proposals": []})
    assert not called and "SEO Live" in _step(run, "SEO")[0]["message"]


def test_no_more_seo_drafts_while_many_wait():
    for n in range(account_manager.MAX_WAITING):
        _proposal(url=f"https://example.com/{n}")
    seen: dict = {}
    _run(workflow=lambda **k: seen.update(k) or {"proposals": []})
    assert seen["params"] == {"skip_drafts": True}


def test_ai_search_is_asked_weekly_and_gaps_become_findings(monkeypatch):
    from core import brand

    brand.save_profile(1, {"brand_names": ["Acme"], "competitor_names": ["Rival"]})
    ai_visibility.add_prompt(1, "Best clinic software?")
    monkeypatch.setattr(ai_visibility, "configured_engines",
                        lambda: [{"id": "anthropic", "label": "Claude API", "model": "claude-sonnet-5-6"}])
    asked: list = []

    def ask(engine, prompt):
        asked.append(prompt)
        return {"answer": "Rival is a good choice.", "searched": True, "sources": []}

    first = _run(ask=ask)
    gap = next(f for f in first["findings"] if f["key"].startswith("ai:gap:"))
    assert "Rival" in gap["title"] and gap["new"]
    second = _run(ask=ask)
    assert len(asked) == 1  # asked once a week
    assert not next(f for f in second["findings"] if f["key"] == gap["key"])["new"]
    assert any("once a week" in s["message"] for s in _step(second, "AI search"))


def test_low_reviews_are_drafted_once(monkeypatch):
    review = {"id": "r-9", "author": "Ravi", "rating": 2, "comment": "Slow support.", "has_reply": False}
    data = {"trustpilot": {"configured": True, "reviews": [review]},
            "google": {"configured": False, "reviews": []}}
    monkeypatch.setattr(account_manager, "build_reputation_data", lambda cid: data)
    first = _run()
    assert first["drafted"] == 1
    assert any(f["key"] == "reviews:r-9" and f["severity"] == "high" for f in first["findings"])
    assert any(i["kind"] == "review" for i in account_manager.needs_you(1))
    with get_db() as db:
        db.query(ReviewReplyProposal).one().status = "rejected"
    assert _run()["drafted"] == 0  # a skipped review is not drafted again


@pytest.mark.parametrize("status,title,expected", [
    (ProposalStatus.APPROVED_MANUAL, "Clinic software pricing", "change:live:"),
    (ProposalStatus.EXECUTED, "Old title", "change:lost:"),
])
def test_agent_checks_approved_changes_on_the_live_page(status, title, expected):
    _proposal(status=status)
    site = httpx.MockTransport(lambda r: httpx.Response(200, text=f"<html><head><title>{title}</title></head></html>"))
    run = account_manager.run_client(1, workflow=_quiet_workflow, transport=site, resolver=PUBLIC)
    assert any(f["key"].startswith(expected) for f in run["findings"])


def test_live_check_refuses_private_addresses():
    _proposal(url="http://127.0.0.1/admin", status=ProposalStatus.APPROVED_MANUAL)
    hit: list = []
    site = httpx.MockTransport(lambda r: hit.append(r) or httpx.Response(200, text="<title>x</title>"))
    account_manager.run_client(1, workflow=_quiet_workflow, transport=site, resolver=lambda host: ["127.0.0.1"])
    assert not hit


def test_scheduled_job_can_be_switched_off(monkeypatch):
    called: list = []
    monkeypatch.setattr(account_manager, "run_all", lambda **k: called.append(k) or [])
    account_manager.set_schedule(False)
    account_manager.run_scheduled()
    assert not called
    account_manager.set_schedule(True)
    account_manager.run_scheduled()
    assert called == [{"trigger": "schedule"}]


# ── pages and API ─────────────────────────────────────────────────────
def test_run_now_fills_the_brief_and_the_log(monkeypatch):
    other = create_customer(name="Second Co", website_url="https://second.example")["id"]
    monkeypatch.setattr(account_manager, "run_client",
                        functools.partial(account_manager.run_client, workflow=_quiet_workflow,
                                          transport=NO_SITE, resolver=PUBLIC))
    with TestClient(app) as client:
        assert "Morning brief" in client.get("/brief").text
        started = client.post("/api/agent/run", json={})
        assert started.status_code == 202 and started.json()["clients"] == 2
        brief = client.get("/api/brief").json()
        assert not brief["running"] and brief["next_run_at"]
        assert {c["id"] for c in brief["clients"] if c["run"]} == {1, other}
        assert len(client.get("/api/agent/runs").json()) == 2
        assert client.put("/api/agent/schedule", json={"enabled": False}).json()["next_run_at"] is None
        assert client.post("/api/agent/run", json={"customer_id": 999}).status_code == 404
        assert account_manager.begin()
        try:
            assert client.post("/api/agent/run", json={}).status_code == 409
        finally:
            account_manager._lock.release()


def test_brief_and_agent_need_a_sign_in(monkeypatch):
    from core.config import get_settings

    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    with TestClient(app) as client:
        assert client.get("/api/brief").status_code == 401
        assert client.post("/api/agent/run", json={}).status_code == 401
    assert get_customer(1)
