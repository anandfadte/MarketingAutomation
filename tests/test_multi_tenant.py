"""Tests for multi-tenant customer onboarding, credential isolation, scoping, Telegram labels, and scheduler."""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.main import app, run_scheduled_weekly_digests_for_all_customers
from connectors.telegram import TelegramApprovalConnector
from core.customers import build_customer_connectors
from core.state import Proposal


def test_default_customer_id_1_exists_and_onboarding_starts_clean():
    client = TestClient(app)

    customers = client.get("/customers").json()
    assert len(customers) == 1
    assert customers[0]["id"] == 1
    assert customers[0]["status"] == "active"

    # Onboard a second customer
    resp = client.post(
        "/customers",
        json={
            "name": "Acme Corp",
            "website_url": "https://acmecorp.com",
            "industry": "B2B SaaS",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    cust = body["customer"]
    assert cust["id"] == 2
    assert cust["name"] == "Acme Corp"
    assert body["redirect_url"] == "/settings?customer_id=2"

    # Every feature flag must default to False and credentials unconfigured
    flags = body["settings"]["phase_flags"]
    assert all(val is False for val in flags.values())
    assert body["settings"]["wordpress_app_password_configured"] is False
    assert body["settings"]["google_refresh_token_configured"] is False


def test_credential_isolation_between_customers():
    client = TestClient(app)
    c2 = client.post("/customers", json={"name": "Acme Corp", "website_url": "https://acmecorp.com"}).json()["customer"]
    c3 = client.post("/customers", json={"name": "Beta Health", "website_url": "https://betahealth.org"}).json()["customer"]

    # Configure WordPress credentials ONLY on customer 2 (Acme Corp)
    save = client.put(
        f"/customers/{c2['id']}/settings",
        json={
            "wordpress_enabled": True,
            "wordpress_base_url": "https://acmecorp.com",
            "wordpress_username": "acme_admin",
            "wordpress_app_password": "secret-acme-wp-password",
            "seo_live": True,
        },
    )
    assert save.status_code == 200
    assert save.json()["wordpress_app_password_configured"] is True

    # Customer 3 must remain completely unconfigured and isolated
    c3_cfg = client.get(f"/customers/{c3['id']}/settings").json()
    assert c3_cfg["wordpress_enabled"] is False
    assert c3_cfg["wordpress_app_password_configured"] is False
    assert c3_cfg["wordpress_base_url"] == ""

    b2 = build_customer_connectors(c2["id"])
    b3 = build_customer_connectors(c3["id"])
    assert b2["wordpress"].is_configured() is True
    assert b3["wordpress"].is_configured() is False

    # Executing an on-page write on Customer 3 cannot use Customer 2's WordPress credentials
    res3 = b3["wordpress"].execute_action("onpage_update", {"url": "https://betahealth.org/about", "title_tag": "About"})
    assert res3.manual_required is True
    assert "apply manually" in res3.message.lower()


def test_proposals_run_history_and_audit_logs_are_scoped_per_customer():
    client = TestClient(app)
    c2 = client.post("/customers", json={"name": "Acme Corp", "website_url": "https://acmecorp.com"}).json()["customer"]

    # Run Google Ads skeleton on customer 1 and customer 2
    r1 = client.post("/agents/google-ads/run", json={"customer_id": 1}).json()
    r2 = client.post("/agents/google-ads/run", json={"customer_id": c2["id"]}).json()
    assert r1["customer_id"] == 1
    assert r2["customer_id"] == c2["id"]

    p1 = client.get("/proposals", params={"customer_id": 1}).json()
    p2 = client.get("/proposals", params={"customer_id": c2["id"]}).json()
    assert len(p1) == 1
    assert len(p2) == 1
    assert p1[0]["proposal_id"] != p2[0]["proposal_id"]
    assert p2[0]["customer_name"] == "Acme Corp"

    runs1 = client.get("/customers/1/runs").json()["runs"]
    runs2 = client.get(f"/customers/{c2['id']}/runs").json()["runs"]
    assert len(runs1) == 1
    assert len(runs2) == 1
    assert runs1[0]["customer_id"] == 1
    assert runs2[0]["customer_id"] == c2["id"]

    logs2 = client.get("/audit-logs", params={"customer_id": c2["id"]}).json()
    assert all(l["customer_id"] == c2["id"] for l in logs2)


def test_telegram_proposal_message_is_prefixed_with_bold_customer_name():
    prop = Proposal(
        customer_id=2,
        customer_name="Acme Corp",
        agent_name="seo_visibility_agent",
        channel="reputation",
        action_type="review_reply",
        title="Reply to 2★ review by Sam",
        summary="Drafted public reply.",
        mock=False,
    )
    msg = TelegramApprovalConnector.format_proposal_message(prop)
    assert msg.startswith("<b>[Acme Corp]</b> Reply to 2★ review by Sam")


def test_scheduled_weekly_digests_run_only_for_active_seo_live_customers():
    client = TestClient(app)
    # Customer 1 has seo_live=True and status=active
    # Customer 2: onboard -> seo_live=False (should NOT run)
    c2 = client.post("/customers", json={"name": "Disabled SEO Co", "website_url": "https://disabled.com"}).json()["customer"]
    # Customer 3: onboard -> seo_live=True, but status=paused (should NOT run)
    c3 = client.post("/customers", json={"name": "Paused Co", "website_url": "https://paused.com"}).json()["customer"]
    client.put(f"/customers/{c3['id']}/settings", json={"seo_live": True, "status": "paused"})
    # Customer 4: onboard -> seo_live=True and status=active (SHOULD run)
    c4 = client.post("/customers", json={"name": "Active Co", "website_url": "https://active.com"}).json()["customer"]
    client.put(f"/customers/{c4['id']}/settings", json={"seo_live": True, "status": "active"})

    ran = run_scheduled_weekly_digests_for_all_customers()
    ran_ids = {r["customer_id"] for r in ran}
    assert ran_ids == {1, c4["id"]}
    assert c2["id"] not in ran_ids
    assert c3["id"] not in ran_ids
