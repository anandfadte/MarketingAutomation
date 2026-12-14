"""Tests for F026 (Fernet credential encryption) and F027 (shared agency authentication)."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

from api.main import app
from core.config import get_settings
from core.crypto import ENC_PREFIX
from core.customers import build_customer_connectors, get_customer_integrations, update_customer_integrations
from db.database import get_db
from db.models import CustomerIntegration


def test_f026_secrets_encrypted_at_rest_and_decrypted_only_in_connector_builder():
    secret_wp_pw = "wp-super-secret-app-password-999"
    secret_tp_key = "tp-secret-api-key-888"

    saved = update_customer_integrations(
        1,
        {
            "wordpress_enabled": True,
            "wordpress_base_url": "https://example.com",
            "wordpress_username": "wpadmin",
            "wordpress_app_password": secret_wp_pw,
            "trustpilot_business_unit_id": "bu-123",
            "trustpilot_api_key": secret_tp_key,
        },
    )

    # API/service view must NEVER expose plaintext secrets
    assert saved["wordpress_app_password_configured"] is True
    assert saved["wordpress_app_password"] == "••••configured"
    assert secret_wp_pw not in str(saved)
    assert secret_tp_key not in str(get_customer_integrations(1))

    # Raw DB column must store Fernet ciphertext with enc:: prefix, never plaintext
    with get_db() as db:
        row = db.query(CustomerIntegration).filter(CustomerIntegration.customer_id == 1).first()
        assert row is not None
        assert row.wordpress_app_password.startswith(ENC_PREFIX)
        assert secret_wp_pw not in row.wordpress_app_password
        assert row.trustpilot_api_key.startswith(ENC_PREFIX)
        assert secret_tp_key not in row.trustpilot_api_key

    # build_customer_connectors() decrypts at point of use
    bundle = build_customer_connectors(1)
    assert bundle["wordpress"].app_password == secret_wp_pw
    assert bundle["trustpilot"].api_key == secret_tp_key
    assert bundle["wordpress"].is_configured() is True


def test_f027_agency_auth_protects_pages_and_api_routes():
    os.environ["AUTH_ENABLED"] = "true"
    get_settings.cache_clear()
    try:
        client = TestClient(app)

        # Unauthenticated HTML pages redirect to /login
        for html_path in ("/", "/settings", "/history"):
            r = client.get(html_path, follow_redirects=False)
            assert r.status_code == 302
            assert r.headers["location"].startswith("/login?next=")

        # Unauthenticated API routes return 401
        for api_path in (
            "/customers",
            "/customers/1/settings",
            "/proposals",
            "/audit-logs",
            "/roadmap",
        ):
            r = client.get(api_path)
            assert r.status_code == 401, f"{api_path} returned {r.status_code}"

        r_agent = client.post("/agents/google-ads/run", json={"customer_id": 1})
        assert r_agent.status_code == 401

        # /health unauthenticated returns minimal status without customer/connector info
        h_anon = client.get("/health").json()
        assert h_anon["status"] == "ok"
        assert h_anon["auth_required"] is True
        assert "customer" not in h_anon

        # /login page is accessible
        assert client.get("/login").status_code == 200

        # Bad password rejected
        bad = client.post("/auth/login", json={"username": "admin", "password": "wrong"})
        assert bad.status_code == 401

        # Valid login issues cookie + bearer token
        ok = client.post("/auth/login", json={"username": "admin", "password": "test-pass-123"})
        assert ok.status_code == 200
        token = ok.json()["access_token"]

        # Cookie-authenticated browser client accesses all protected routes
        assert client.get("/").status_code == 200
        assert client.get("/settings").status_code == 200
        assert client.get("/history").status_code == 200
        assert client.get("/customers").status_code == 200
        assert client.get("/proposals").status_code == 200
        assert client.get("/audit-logs").status_code == 200
        assert client.post("/agents/google-ads/run", json={"customer_id": 1}).status_code == 200
        assert "customer" in client.get("/health").json()

        # Logout clears cookie
        client.post("/auth/logout")
        assert client.get("/customers").status_code == 401

        # Bearer token works independently of cookies
        bearer_client = TestClient(app)
        assert bearer_client.get("/customers", headers={"Authorization": f"Bearer {token}"}).status_code == 200

        # Telegram webhook stays reachable without browser session
        wh = bearer_client.post("/webhooks/telegram", json={"update_id": 1})
        assert wh.status_code == 200
    finally:
        os.environ["AUTH_ENABLED"] = "false"
        get_settings.cache_clear()
