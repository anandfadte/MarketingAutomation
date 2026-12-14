"""Google Business Profile connector (Full Build — listing data + review read/reply)."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from connectors.base import BaseConnector, ConnectorHealth, WriteResult
from core.config import get_settings

logger = logging.getLogger(__name__)

GBP_SCOPES = ["https://www.googleapis.com/auth/business.manage"]


class GoogleBusinessProfileConnector(BaseConnector):
    """Connects to Google Business Profile APIs for NAP/listing details, Q&A, and review read/reply."""

    connector_name = "google_business_profile"
    is_mock = False

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        account_id: str | None = None,
        location_id: str | None = None,
    ) -> None:
        settings = get_settings()
        self.client_id = client_id if client_id is not None else settings.google_client_id
        self.client_secret = client_secret if client_secret is not None else settings.google_client_secret
        self.refresh_token = refresh_token if refresh_token is not None else (
            settings.gbp_refresh_token or settings.google_refresh_token
        )
        self.account_id = account_id if account_id is not None else settings.gbp_account_id
        self.location_id = location_id if location_id is not None else settings.gbp_location_id

    def is_configured(self) -> bool:
        return bool(
            self.client_id
            and self.client_secret
            and self.refresh_token
            and self.account_id
            and self.location_id
            and "your-" not in self.refresh_token
            and "1234567890" not in self.account_id
        )

    def health_check(self) -> ConnectorHealth:
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail="GBP API configured" if configured else "GBP account/location/OAuth credentials not set",
        )

    def _access_token(self) -> str:
        creds = Credentials(
            token=None,
            refresh_token=self.refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self.client_id,
            client_secret=self.client_secret,
            scopes=GBP_SCOPES,
        )
        creds.refresh(Request())
        return creds.token or ""

    def _normalize_location_path(self, location_id: str | None = None) -> str:
        loc = location_id or self.location_id
        acct = self.account_id
        if loc.startswith("accounts/"):
            return loc
        acct_part = acct if acct.startswith("accounts/") else f"accounts/{acct}"
        loc_part = loc if loc.startswith("locations/") else f"locations/{loc}"
        return f"{acct_part}/{loc_part}"

    def fetch_listing_details(self, *, location_id: str | None = None) -> dict[str, Any]:
        """Fetch NAP, primary category, and metadata via Business Information API v1."""
        token = self._access_token()
        loc_name = location_id or self.location_id
        if not loc_name.startswith("locations/"):
            loc_name = f"locations/{loc_name.split('/')[-1]}"
        url = f"https://mybusinessbusinessinformation.googleapis.com/v1/{loc_name}"
        params = {"readMask": "name,title,storefrontAddress,phoneNumbers,websiteUri,categories"}
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
            data = resp.json()

        return {
            "name": data.get("name", loc_name),
            "title": data.get("title", ""),
            "phone": data.get("phoneNumbers", {}).get("primaryPhone", ""),
            "website_uri": data.get("websiteUri", ""),
            "address": data.get("storefrontAddress", {}),
            "primary_category": data.get("categories", {}).get("primaryCategory", {}).get("displayName", ""),
        }

    def fetch_qna(self, *, location_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch Business Profile Q&A questions."""
        token = self._access_token()
        loc_name = location_id or self.location_id
        if not loc_name.startswith("locations/"):
            loc_name = f"locations/{loc_name.split('/')[-1]}"
        url = f"https://mybusinessqanda.googleapis.com/v1/{loc_name}/questions"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
            data = resp.json()
        return data.get("questions", [])

    def fetch_reviews(self, *, location_id: str | None = None, page_size: int = 25) -> list[dict[str, Any]]:
        """Fetch reviews for the GBP location."""
        token = self._access_token()
        loc_path = self._normalize_location_path(location_id)
        url = f"https://mybusiness.googleapis.com/v4/{loc_path}/reviews"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, params={"pageSize": page_size}, headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
            data = resp.json()

        star_map = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}
        reviews: list[dict[str, Any]] = []
        for rev in data.get("reviews", []):
            rating_str = rev.get("starRating", "FIVE")
            reviews.append(
                {
                    "platform": "google_business_profile",
                    "review_id": rev.get("reviewId") or rev.get("name", "").split("/")[-1],
                    "review_name": rev.get("name", ""),
                    "author": rev.get("reviewer", {}).get("displayName", "Anonymous"),
                    "rating": star_map.get(rating_str, 5),
                    "comment": rev.get("comment", ""),
                    "has_reply": bool(rev.get("reviewReply")),
                    "existing_reply": rev.get("reviewReply", {}).get("comment", ""),
                    "created_at": rev.get("createTime", ""),
                    "mock": False,
                }
            )
        return reviews

    def fetch_data(self, *, location_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if not self.is_configured():
            return {
                "configured": False,
                "mock": False,
                "listing": None,
                "qna": [],
                "reviews": [],
                "error": "Google Business Profile credentials not configured.",
            }

        errors: list[str] = []
        listing: dict[str, Any] | None = None
        qna: list[dict[str, Any]] = []
        reviews: list[dict[str, Any]] = []

        try:
            listing = self.fetch_listing_details(location_id=location_id)
        except Exception as exc:
            errors.append(f"GBP listing fetch failed: {exc}")

        try:
            qna = self.fetch_qna(location_id=location_id)
        except Exception as exc:
            errors.append(f"GBP Q&A fetch failed: {exc}")

        try:
            reviews = self.fetch_reviews(location_id=location_id)
        except Exception as exc:
            errors.append(f"GBP reviews fetch failed: {exc}")

        return {
            "configured": True,
            "mock": False,
            "listing": listing,
            "qna": qna,
            "reviews": reviews,
            "errors": errors,
        }

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Post an approved reply to a Google Business Profile review."""
        if action_type != "review_reply" or payload.get("platform") != "google_business_profile":
            return super().execute_action(action_type, payload)

        if not self.is_configured():
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message="Approved — apply manually (Google Business Profile API credentials not configured).",
                data=payload,
            )

        review_id = payload.get("review_id", "")
        reply_text = payload.get("reply_text", "")
        location_id = payload.get("location_id")
        loc_path = self._normalize_location_path(location_id)
        url = f"https://mybusiness.googleapis.com/v4/{loc_path}/reviews/{review_id}/reply"

        try:
            token = self._access_token()
            with httpx.Client(timeout=20.0) as client:
                resp = client.put(
                    url,
                    json={"comment": reply_text},
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                body = resp.json()
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=False,
                external_id=review_id,
                message=f"Posted reply to Google Business Profile review {review_id}.",
                data=body,
            )
        except Exception as exc:
            logger.error("GBP review reply failed: %s", exc)
            return WriteResult(
                success=False,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message=f"GBP reply API call failed ({exc}); apply manually.",
                data=payload,
            )
