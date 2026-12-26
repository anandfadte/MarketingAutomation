"""Screens must not call demo or unconnected features 'Live'."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from api.main import app
from core.customers import get_customer_connector_health, update_customer_integrations

API = Path(__file__).resolve().parents[1] / "api"


def _page(name: str) -> str:
    return (API / name).read_text(encoding="utf-8")


def test_old_saved_ads_switches_cannot_make_roadmap_say_live():
    client = TestClient(app)
    update_customer_integrations(1, {"google_ads_live": True, "meta_ads_live": True, "content_live": True})
    try:
        phases = client.get("/roadmap").json()["phases"]
    finally:
        update_customer_integrations(1, {"google_ads_live": False, "meta_ads_live": False, "content_live": False})
    for phase in phases[1:]:
        assert phase["enabled"] is False
        assert phase["status"] == "DEMO ONLY (NOT BUILT)"


def test_dashboard_connector_names_match_the_real_connectors():
    real = {c["connector"] for c in get_customer_connector_health(1)}
    page = _page("dashboard.html")
    sources = re.search(r"SEO_SOURCES = \[(.*?)\]", page).group(1)
    names = re.search(r"CONNECTOR_NAMES = \{(.*?)\};", page, re.S).group(1)
    assert set(re.findall(r"'(\w+)'", sources)) <= real
    assert real - {"geo_visibility"} <= set(re.findall(r"(\w+):", names))


def test_screens_do_not_offer_or_claim_live_ads():
    dashboard = _page("dashboard.html")
    for text in ("Phase 2 · Live", "Phase 3 · Live", "Phase 5 · Live", "Run Skeleton", ">Live</span>"):
        assert text not in dashboard
    for flag in ("flag-google_ads_live", "flag-meta_ads_live", "flag-content_live"):
        assert flag not in _page("settings.html")
    assert "google_ads_live" not in _page("portal.html")
    assert ">Live</span>" not in _page("history.html")
