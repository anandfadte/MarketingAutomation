"""Read-only Google Ads API client (REST).

Nothing here changes an ad account: it lists accounts and runs report queries. Since September 2026
Google ties API access to the Cloud project that owns the OAuth app, so no developer token is sent.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx

API_VERSION = "v26"
API_ROOT = f"https://googleads.googleapis.com/{API_VERSION}"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/adwords"
DAYS = 30
MAX_PAGES = 20
MAX_TERMS = 5000
MAX_ACCOUNTS = 200


class GoogleAdsError(ValueError):
    """Google refused or could not be reached; the message says what to do about it."""


def _reason(response: httpx.Response) -> str:
    """A Google error in words a person can act on."""
    try:
        body = response.json()
        error = (body[0] if isinstance(body, list) else body).get("error", {})
    except Exception:
        return f"Google Ads answered with error {response.status_code}. Try again later."
    codes = [str(v) for detail in error.get("details", []) for item in detail.get("errors", [])
             for v in (item.get("errorCode") or {}).values()]
    codes += [str(d.get("reason", "")) for d in error.get("details", []) if d.get("reason")]
    message = str(error.get("message", ""))
    if {"CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION", "ACTION_NOT_PERMITTED", "DEVELOPER_TOKEN_NOT_APPROVED"} & set(codes):
        return ("Your Google Cloud project only has test access. Open the Google Ads API Overview page in "
                "Google Cloud and apply for Explorer access.")
    if "SERVICE_DISABLED" in codes or "has not been used in project" in message:
        return "The Google Ads API is not enabled. Enable it in your Google Cloud project, wait a few minutes and retry."
    if "USER_PERMISSION_DENIED" in codes:
        return "The Google login you connected has no access to this ad account."
    if "CUSTOMER_NOT_ENABLED" in codes:
        return "This ad account is not active yet. Finish its setup and billing in Google Ads."
    if response.status_code == 401:
        return "Google no longer accepts the connection. Disconnect and connect Google Ads again."
    if response.status_code == 429:
        return "Google's daily limit for this project is used up. Try again tomorrow."
    return f"Google Ads refused the request: {message[:200] or response.status_code}"


class GoogleAdsClient:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._oauth = {"client_id": client_id, "client_secret": client_secret,
                       "refresh_token": refresh_token, "grant_type": "refresh_token"}
        self._http = httpx.Client(timeout=30.0, transport=transport)
        self._token = ""

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise GoogleAdsError("Google could not be reached. Try again in a few minutes.") from exc

    def _headers(self, login_id: str = "") -> dict[str, str]:
        if not self._token:
            response = self._send("POST", TOKEN_URL, data=self._oauth)
            token = response.json().get("access_token") if response.status_code == 200 else None
            if not token:
                raise GoogleAdsError("The Google Ads sign-in has expired or was withdrawn. Connect Google Ads again. "
                                     "(An OAuth app left in testing mode expires every 7 days.)")
            self._token = token
        headers = {"Authorization": f"Bearer {self._token}"}
        if login_id:
            headers["login-customer-id"] = login_id
        return headers

    def search(self, account_id: str, query: str, login_id: str = "") -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page = None
        for _ in range(MAX_PAGES):
            body = {"query": query} | ({"pageToken": page} if page else {})
            response = self._send("POST", f"{API_ROOT}/customers/{account_id}/googleAds:search",
                                  headers=self._headers(login_id), json=body)
            if response.status_code != 200:
                raise GoogleAdsError(_reason(response))
            data = response.json()
            rows += data.get("results", [])
            page = data.get("nextPageToken")
            if not page:
                break
        return rows

    def list_accounts(self) -> list[dict[str, str]]:
        """Every ad account the signed-in person can read, including those under a manager account."""
        response = self._send("GET", f"{API_ROOT}/customers:listAccessibleCustomers", headers=self._headers())
        if response.status_code != 200:
            raise GoogleAdsError(_reason(response))
        found: dict[str, dict[str, str]] = {}
        failure: GoogleAdsError | None = None
        for resource in response.json().get("resourceNames", [])[:MAX_ACCOUNTS]:
            account_id = resource.split("/")[-1]
            try:
                rows = self.search(account_id, "SELECT customer.id, customer.descriptive_name, "
                                               "customer.currency_code, customer.manager FROM customer")
                if not rows:
                    continue
                own = rows[0].get("customer", {})
                if not own.get("manager"):
                    found.setdefault(account_id, _account(own, ""))
                    continue
                for row in self.search(account_id, (
                        "SELECT customer_client.id, customer_client.descriptive_name, customer_client.currency_code, "
                        "customer_client.manager FROM customer_client WHERE customer_client.status = 'ENABLED'"), account_id):
                    child = row.get("customerClient", {})
                    if not child.get("manager"):
                        found.setdefault(str(child.get("id")), _account(child, account_id))
            except GoogleAdsError as exc:
                failure = exc  # a closed or half set-up account must not hide the others
        if not found and failure:
            raise failure
        return sorted(found.values(), key=lambda a: a["name"].lower())

    def report(self, account_id: str, login_id: str, kind: str, *, days: int = DAYS,
               today: date | None = None) -> dict[str, Any]:
        """The last ``days`` days, today included, shaped like a parsed export so one analysis serves both."""
        today = today or date.today()
        start = today - timedelta(days=days)
        period = f"segments.date BETWEEN '{start.isoformat()}' AND '{today.isoformat()}'"
        metrics = ("metrics.cost_micros, metrics.clicks, metrics.impressions, metrics.conversions, "
                   "metrics.conversions_value")
        if kind == "search_terms":
            query = (f"SELECT search_term_view.search_term, search_term_view.status, campaign.name, ad_group.name, "
                     f"customer.currency_code, {metrics} FROM search_term_view WHERE {period} "
                     f"ORDER BY metrics.cost_micros DESC LIMIT {MAX_TERMS}")
        else:
            query = (f"SELECT campaign.name, customer.currency_code, {metrics} FROM campaign "
                     f"WHERE campaign.status = 'ENABLED' AND {period}")

        currency, rows = "", {}
        for item in self.search(account_id, query, login_id):
            campaign = item.get("campaign", {}).get("name", "")
            ad_group = item.get("adGroup", {}).get("name", "")
            view = item.get("searchTermView", {})
            name = view.get("searchTerm", "") if kind == "search_terms" else campaign
            if not name:
                continue
            currency = currency or item.get("customer", {}).get("currencyCode", "")
            row = rows.setdefault((name.lower(), campaign.lower(), ad_group.lower()), {
                "name": name, "campaign": campaign, "ad_group": ad_group, "ad_set": "",
                "status": str(view.get("status", "")).lower().replace("_", " "), "cost": 0.0, "clicks": 0.0,
                "impressions": 0.0, "conversions": 0.0, "value": 0.0, "frequency": None,
            })
            # Google leaves zero values out and sends large whole numbers as text.
            values = item.get("metrics", {})
            row["cost"] += float(values.get("costMicros", 0)) / 1_000_000
            row["clicks"] += float(values.get("clicks", 0))
            row["impressions"] += float(values.get("impressions", 0))
            row["conversions"] += float(values.get("conversions", 0))
            row["value"] += float(values.get("conversionsValue", 0))
        for row in rows.values():
            row["ctr"] = round(100 * row["clicks"] / row["impressions"], 2) if row["impressions"] else 0.0
        return {"platform": "google", "kind": kind, "currency": currency,
                "period": f"{start.isoformat()} to {today.isoformat()}",
                "rows": [r for r in rows.values() if r["cost"] or r["clicks"]], "has_status": kind == "search_terms"}


def _account(data: dict[str, Any], login_id: str) -> dict[str, str]:
    account_id = str(data.get("id", ""))
    return {"id": account_id, "name": data.get("descriptiveName") or f"Account {account_id}",
            "currency": data.get("currencyCode", ""), "login_id": login_id}
