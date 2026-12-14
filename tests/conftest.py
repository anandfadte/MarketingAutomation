"""Pytest fixtures configuring isolated test DB, test Fernet key, and safe offline defaults."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest
from cryptography.fernet import Fernet

# Ensure test env before importing app settings
os.environ["APP_ENV"] = "test"
os.environ["LLM_PROVIDER"] = "none"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""
os.environ["TELEGRAM_WEBHOOK_SECRET"] = ""
os.environ["CREDENTIALS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["AUTH_ENABLED"] = "false"
os.environ["AUTH_SECRET_KEY"] = "test-auth-secret-key-not-for-prod"
os.environ["AGENCY_USERNAME"] = "admin"

from agents.orchestrator import reset_orchestrator
from core.auth import hash_password
from core.config import get_settings
from db.database import init_db, reset_engine

os.environ["AGENCY_PASSWORD_HASH"] = hash_password("test-pass-123", iterations=10_000)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give every test a clean SQLite database and fresh LangGraph MemorySaver."""
    from agents.seo_visibility_agent import SEOVisibilityAgent

    # Avoid unintended live external HTTP calls in unrelated offline unit tests,
    # while allowing explicit MockTransport tests to exercise the real method.
    orig_fetch_geo = SEOVisibilityAgent.fetch_geo_readiness

    def _safe_geo_fetch(self, **kwargs):
        if kwargs.get("transport") is not None:
            return orig_fetch_geo(self, **kwargs)
        return {
            "checked": False,
            "llms_txt_checked": False,
            "schema_checked": False,
            "reason": "Offline test default",
            "errors": [],
        }

    monkeypatch.setattr(SEOVisibilityAgent, "fetch_geo_readiness", _safe_geo_fetch)

    db_file = tmp_path / "test_marketing_mvp.sqlite"
    db_url = f"sqlite:///{db_file.as_posix()}"
    os.environ["DATABASE_URL"] = db_url
    os.environ["AUTH_ENABLED"] = "false"
    get_settings.cache_clear()
    reset_engine(db_url)
    reset_orchestrator()
    init_db()
    yield
    os.environ["AUTH_ENABLED"] = "false"
    get_settings.cache_clear()
    reset_orchestrator()
