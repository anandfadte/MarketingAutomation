"""Tests for Phase 2/3/5 skeletons, FastAPI endpoints, and client kill switch."""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.main import app


def test_roadmap_and_health_endpoints():
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "Marketing Automation Leap" in root.text

    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert "Customer Settings" in settings_page.text

    health = client.get("/health")
    assert health.status_code == 200
    h_data = health.json()
    assert h_data["status"] == "ok"
    assert h_data["database_healthy"] is True
    assert h_data["phase_flags"]["seo_live"] is True
    assert h_data["phase_flags"]["google_ads_live"] is False
    assert h_data["phase_flags"]["meta_ads_live"] is False
    assert h_data["phase_flags"]["content_live"] is False

    roadmap = client.get("/roadmap")
    assert roadmap.status_code == 200
    phases = roadmap.json()["phases"]
    assert [p["phase"] for p in phases] == [1, 2, 3, 5]


def test_all_skeleton_agent_endpoints_produce_demo_proposals_through_approval_gate():
    client = TestClient(app)

    # Phase 2: Google Ads skeleton
    g_resp = client.post("/agents/google-ads/run", json={"client_id": "client-1"})
    assert g_resp.status_code == 200
    g_data = g_resp.json()
    assert g_data["status"] == "awaiting_approval"
    assert g_data["mock"] is True
    assert "DEMO DATA" in g_data["demo_banner"]
    assert g_data["proposals"][0]["mock"] is True
    assert "[DEMO DATA]" in g_data["proposals"][0]["title"]

    # Phase 3: Meta Ads skeleton
    m_resp = client.post("/agents/meta-ads/run", json={"client_id": "client-1"})
    assert m_resp.status_code == 200
    m_data = m_resp.json()
    assert m_data["status"] == "awaiting_approval"
    assert m_data["mock"] is True
    assert m_data["proposals"][0]["mock"] is True
    assert "[DEMO DATA]" in m_data["proposals"][0]["title"]

    # Phase 5: Content & Email skeleton
    c_resp = client.post("/agents/content/run", json={"client_id": "client-1"})
    assert c_resp.status_code == 200
    c_data = c_resp.json()
    assert c_data["status"] == "awaiting_approval"
    assert c_data["mock"] is True
    assert len(c_data["proposals"]) == 2
    assert {p["action_type"] for p in c_data["proposals"]} == {"social_post_draft", "nurture_email_draft"}

    # Approve both Phase 5 proposals via API
    for prop in c_data["proposals"]:
        dec = client.post(
            f"/proposals/{prop['proposal_id']}/decide",
            json={"decision": "approve", "actor": "reviewer"},
        )
        assert dec.status_code == 200

    # Verify proposals list & audit log
    props_list = client.get("/proposals", params={"client_id": "client-1"}).json()
    assert len(props_list) >= 4
    logs = client.get("/audit-logs", params={"client_id": "client-1"}).json()
    assert len(logs) >= 4


def test_kill_switch_blocks_agent_proposals():
    client = TestClient(app)
    ks = client.post(
        "/clients/paused-client/kill-switch",
        json={"is_paused": True, "paused_channels": ["google_ads"]},
    )
    assert ks.status_code == 200

    res = client.post("/agents/google-ads/run", json={"client_id": "paused-client"})
    assert res.status_code == 200
    data = res.json()
    assert data["proposals"] == []
    assert "is paused" in data["digest_markdown"]

    # Also verify customer-level status="paused" kill switch
    c2 = client.post("/customers", json={"name": "Paused Tenant", "website_url": "https://paused.test"}).json()["customer"]
    client.patch(f"/customers/{c2['id']}", json={"status": "paused"})
    res2 = client.post("/agents/meta-ads/run", json={"customer_id": c2["id"]}).json()
    assert res2["proposals"] == []
    assert "is paused" in res2["digest_markdown"]
