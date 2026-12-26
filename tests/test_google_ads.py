"""The direct Google Ads connection, run against a stand-in for Google."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

import api.main as main
from connectors.google_ads import GoogleAdsClient, GoogleAdsError
from core import account_manager, ads_analysis, google_ads_sync
from core.agency_config import get_agency_config, set_agency_config
from core.approval import list_proposals
from core.config import get_settings
from core.customers import create_customer, get_customer_integrations

client = TestClient(main.app)


def _term(term, cost, conversions=0, status="NONE", clicks=20):
    metrics = {"costMicros": str(int(cost * 1_000_000)), "clicks": str(clicks), "impressions": "400"}
    if conversions:  # Google leaves zeros out
        metrics |= {"conversions": conversions, "conversionsValue": conversions * 5000}
    return {"searchTermView": {"searchTerm": term, "status": status}, "campaign": {"name": "Implants"},
            "adGroup": {"name": "Main"}, "customer": {"currencyCode": "INR"}, "metrics": metrics}


class Google:
    """Answers the few calls the app makes: a manager account 100 with one client account 200."""

    def __init__(self):
        self.terms = [_term("dental implant cost", 850, 5), _term("free dental camp", 400),
                      _term("dental assistant jobs", 300)]
        self.campaigns = [{"campaign": {"name": "Implants"}, "customer": {"currencyCode": "INR"},
                           "metrics": {"costMicros": "1550000000", "clicks": "60", "impressions": "1200",
                                       "conversions": 5}}]
        self.fail: dict | None = None
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(200, json={"access_token": "at-1"})
        if url.endswith("customers:listAccessibleCustomers"):
            return httpx.Response(200, json={"resourceNames": ["customers/100"]})
        if self.fail:
            return httpx.Response(403, json=self.fail)
        query = json.loads(request.content)["query"]
        if "FROM customer_client" in query:
            return httpx.Response(200, json={"results": [
                {"customerClient": {"id": "100", "descriptiveName": "Agency", "manager": True}},
                {"customerClient": {"id": "200", "descriptiveName": "Bright Smile Ads", "currencyCode": "INR"}}]})
        if "FROM customer" in query:
            return httpx.Response(200, json={"results": [{"customer": {"id": "100", "manager": True}}]})
        return httpx.Response(200, json={"results": self.terms if "search_term_view" in query else self.campaigns})


@pytest.fixture
def google(monkeypatch):
    fake = Google()
    monkeypatch.setattr(google_ads_sync, "TRANSPORT", httpx.MockTransport(fake))
    set_agency_config("google_oauth_client_id", "app-id")
    set_agency_config("google_oauth_client_secret", "app-secret")
    set_agency_config("google_ads_refresh_token", "rt-ads")
    return fake


def _link(customer_id=1):
    return client.put(f"/api/customers/{customer_id}/google-ads/account", json={"account_id": "200"})


def _pull():
    return client.post("/api/customers/1/google-ads/sync")


def _actions(status=None):
    return [p for p in list_proposals(customer_id=1, agent_name=ads_analysis.AGENT_NAME, limit=100)
            if status is None or p["status"] == status]


def _negatives(status="pending"):
    return [p for p in _actions(status) if p["action_type"] == "ads_negative_keywords"]


def test_accounts_under_a_manager_are_listed_and_read_through_it(google):
    assert client.get("/api/google-ads/accounts").json() == [
        {"id": "200", "name": "Bright Smile Ads", "currency": "INR", "login_id": "100"}]
    assert _link().status_code == 200
    assert _pull().status_code == 200
    reads = [r for r in google.seen if "/customers/200/" in str(r.url)]
    assert reads and all(r.headers["login-customer-id"] == "100" for r in reads)
    assert all(r.headers["authorization"] == "Bearer at-1" and "developer-token" not in r.headers for r in reads)
    assert all(str(r.url).endswith("googleAds:search") for r in reads)  # nothing but reading


def test_a_pull_becomes_reports_and_actions(google):
    _link()
    result = _pull().json()
    assert result["reports"] == 2 and result["new_actions"] >= 2
    data = client.get("/api/customers/1/ads").json()
    terms = next(r for r in data["reports"] if r["kind"] == "search_terms")
    assert (terms["source"], terms["is_sample"], terms["currency"]) == ("api", False, "INR")
    assert terms["totals"]["flagged_spend"] == 700 and terms["totals"]["spend"] == 1550
    assert _negatives()[0]["after_state"]["negative_keywords"] == "[free dental camp]\n[dental assistant jobs]"
    assert data["google_ads"]["connected"] and data["google_ads"]["account_id"] == "200"
    assert data["google_ads"]["last_synced"]


def test_pulling_again_keeps_what_is_waiting_instead_of_stacking(google):
    _link()
    _pull()
    before = {p["proposal_id"] for p in _actions("pending")}
    assert _pull().json()["new_actions"] == 0
    assert {p["proposal_id"] for p in _actions("pending")} == before and len(_actions()) == len(before)
    newest = next(r for r in client.get("/api/customers/1/ads").json()["reports"] if r["kind"] == "search_terms")
    assert _negatives()[0]["payload"]["report_id"] == newest["id"]  # still shown under the newest figures


def test_changed_figures_replace_the_waiting_action(google):
    _link()
    _pull()
    old = _negatives()[0]["proposal_id"]
    google.terms.append(_term("dental college admission", 200))
    _pull()
    assert [p["proposal_id"] for p in _negatives("rejected")] == [old]
    assert "[dental college admission]" in _negatives()[0]["after_state"]["negative_keywords"]


def test_terms_already_decided_are_not_proposed_again(google):
    _link()
    _pull()
    proposal = _negatives()[0]
    client.post(f"/proposals/{proposal['proposal_id']}/decide", json={"decision": "reject", "actor": "t"})
    _pull()
    assert _negatives() == []
    google.terms.append(_term("dental college admission", 200))
    _pull()
    assert _negatives()[0]["after_state"]["negative_keywords"] == "[dental college admission]"


def test_an_account_serves_one_client_only(google):
    other = create_customer(name="Other Co", website_url="https://other.example")
    assert _link().status_code == 200
    refused = _link(other["id"])
    assert refused.status_code == 409 and "already belongs to" in refused.json()["detail"]
    assert client.put("/api/customers/1/google-ads/account", json={"account_id": "999"}).status_code == 409


def test_google_refusals_are_explained_in_plain_words(google):
    _link()
    google.fail = {"error": {"code": 403, "message": "nope", "details": [
        {"errors": [{"errorCode": {"authorizationError": "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"}}]}]}}
    response = _pull()
    assert response.status_code == 409 and "Explorer access" in response.json()["detail"]


def test_an_expired_sign_in_asks_to_connect_again():
    transport = httpx.MockTransport(lambda r: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(GoogleAdsError, match="Connect Google Ads again"):
        GoogleAdsClient("a", "b", "c", transport=transport).list_accounts()


def test_morning_agent_pulls_the_connected_account(google):
    _link()
    run = account_manager.run_client(1, workflow=lambda **kwargs: {})
    ads = [s for s in run["steps"] if s["area"] == "Ads"]
    assert ads[0]["status"] == "ok" and "Bright Smile Ads" in ads[0]["message"]
    assert any("₹700 of Google Ads spend shows no result" == f["title"] for f in run["findings"])
    again = account_manager.run_client(1, workflow=lambda **kwargs: {})
    assert not any(f["new"] for f in again["findings"] if f["area"] == "Ads")


def test_nothing_is_called_until_a_client_has_an_account(google):
    account_manager.run_client(1, workflow=lambda **kwargs: {})
    assert google.seen == []
    assert _pull().status_code == 409


def test_disconnect_forgets_the_sign_in(google):
    assert client.delete("/api/google-ads/connection").status_code == 200
    assert get_agency_config("google_ads_refresh_token") == "" and not google_ads_sync.connected()
    assert get_customer_integrations(1) is not None


# ── signing in ────────────────────────────────────────────────────────
def _consent(path, base="https://app.example"):
    response = TestClient(main.app, base_url=base).get(path, follow_redirects=False)
    return response, parse_qs(urlparse(response.headers.get("location", "")).query)


def test_connect_asks_google_for_ads_access_on_an_https_address(google):
    response, query = _consent("/auth/google-ads/connect?customer_id=1", base="http://app.example")
    assert response.status_code == 302
    assert query["scope"] == ["https://www.googleapis.com/auth/adwords"]
    assert query["redirect_uri"] == ["https://app.example/auth/google/callback"]
    assert _consent("/auth/google/connect?customer_id=1", base="http://localhost:8765")[1]["redirect_uri"] == [
        "http://localhost:8765/auth/google/callback"]


def test_returning_from_google_stores_the_connection(google, monkeypatch):
    set_agency_config("google_ads_refresh_token", "")
    reply = {"refresh_token": "rt-new", "scope": "https://www.googleapis.com/auth/adwords"}
    monkeypatch.setattr("requests.post", lambda *a, **k: type("R", (), {"json": lambda self: reply})())
    state = main._make_google_state(1, "ads")
    response = client.get(f"/auth/google/callback?code=abc&state={state}", follow_redirects=False)
    assert response.headers["location"] == "/ads?customer_id=1&google_ads=connected"
    assert get_agency_config("google_ads_refresh_token") == "rt-new"
    # Search Console keeps its own token
    assert not get_customer_integrations(1)["google_refresh_token_configured"]


def test_starting_a_connection_needs_a_signed_in_agency_user(google, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    for path in ("/auth/google-ads/connect?customer_id=1", "/auth/google/connect?customer_id=1",
                 "/api/google-ads/accounts"):
        response = TestClient(main.app).get(path, follow_redirects=False)
        assert response.status_code in (302, 401), path
        assert "accounts.google.com" not in response.headers.get("location", ""), path
    state = main._make_google_state(1, "ads")
    response = TestClient(main.app).get(f"/auth/google/callback?code=abc&state={state}", follow_redirects=False)
    assert response.headers["location"].startswith("/login")
