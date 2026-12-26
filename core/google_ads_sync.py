"""The agency's Google Ads connection: one sign-in, one ad account per client, pulled into the Ads page."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

import httpx

from connectors.google_ads import DAYS, SCOPE, GoogleAdsClient, GoogleAdsError
from core import ads_analysis
from core.agency_config import get_agency_config, set_agency_config
from core.audit_log import log_event
from core.customers import get_customer_integrations, list_customers, update_customer_integrations

# Tests replace this with a stand-in for Google.
TRANSPORT: httpx.BaseTransport | None = None


def app_ready() -> bool:
    return bool(get_agency_config("google_oauth_client_id") and get_agency_config("google_oauth_client_secret"))


def connected() -> bool:
    return app_ready() and bool(get_agency_config("google_ads_refresh_token"))


def account_for(customer_id: int) -> str:
    return re.sub(r"\D", "", get_customer_integrations(customer_id).get("google_ads_customer_id") or "")


def status(customer_id: int) -> dict[str, Any]:
    """What the screens need, without calling Google."""
    synced = [r for r in ads_analysis.latest_reports(customer_id, include_sample=False) if r["source"] == "api"]
    return {"app_ready": app_ready(), "connected": connected(), "account_id": account_for(customer_id),
            "last_synced": max((r["created_at"] for r in synced), default=None)}


def save_connection(refresh_token: str) -> None:
    set_agency_config("google_ads_refresh_token", refresh_token)
    set_agency_config("google_ads_connected_at", datetime.now(timezone.utc).isoformat())


def disconnect() -> None:
    set_agency_config("google_ads_refresh_token", "")
    set_agency_config("google_ads_connected_at", "")


def _client() -> GoogleAdsClient:
    if not connected():
        raise GoogleAdsError("Google Ads is not connected. Connect it on the Ads page.")
    return GoogleAdsClient(get_agency_config("google_oauth_client_id"), get_agency_config("google_oauth_client_secret"),
                           get_agency_config("google_ads_refresh_token"), transport=TRANSPORT)


def accounts() -> list[dict[str, str]]:
    client = _client()
    try:
        return client.list_accounts()
    finally:
        client.close()


def choose_account(customer_id: int, account_id: str) -> dict[str, str]:
    """Give a client its ad account. One account never serves two clients, so their figures cannot mix."""
    wanted = re.sub(r"\D", "", account_id or "")
    if not wanted:
        update_customer_integrations(customer_id, {"google_ads_customer_id": ""})
        return {"id": "", "name": ""}
    match = next((a for a in accounts() if a["id"] == wanted), None)
    if match is None:
        raise GoogleAdsError("The connected Google login cannot see that ad account.")
    for other in list_customers():
        if other["id"] != customer_id and account_for(other["id"]) == wanted:
            raise GoogleAdsError(f"That ad account already belongs to {other['name']}.")
    update_customer_integrations(customer_id, {"google_ads_customer_id": wanted})
    return match


def sync(customer_id: int) -> dict[str, Any]:
    """Pull the last 30 days of campaigns and search terms and put what they show in the approval queue."""
    wanted = account_for(customer_id)
    if not wanted:
        raise GoogleAdsError("Choose this client's Google Ads account first.")
    client = _client()
    try:
        account = next((a for a in client.list_accounts() if a["id"] == wanted), None)
        if account is None:
            raise GoogleAdsError("The connected Google login cannot see this client's ad account.")
        # Search terms go in last so that they are shown first.
        pulled = [client.report(wanted, account["login_id"], kind) for kind in ("campaigns", "search_terms")]
    finally:
        client.close()

    target = get_customer_integrations(customer_id).get("target_cpa") or None
    new_actions, reports = 0, []
    for parsed in pulled:
        if not parsed["rows"]:
            continue
        parsed["currency"] = parsed["currency"] or account["currency"]
        report = ads_analysis.import_parsed(customer_id, parsed, source="api", target_cpa=target,
                                            filename=account["name"])
        new_actions += report["proposals_staged"]
        reports.append(report)
    log_event(event_type="google_ads_synced", customer_id=customer_id, client_id=f"customer-{customer_id}",
              agent_name=ads_analysis.AGENT_NAME,
              summary=f"Pulled {DAYS} days from Google Ads account {account['name']}: {new_actions} new action(s).")
    message = (f"Pulled the last {DAYS} days. {new_actions} new action(s) are waiting for your approval." if reports
               else f"Connected, but this account has no spend or clicks in the last {DAYS} days yet.")
    return {"account": account["name"], "reports": len(reports), "new_actions": new_actions, "message": message}
