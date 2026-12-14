"""Trustpilot Business API connector (Full Build — review read/reply)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from connectors.base import BaseConnector, ConnectorHealth, WriteResult
from core.config import get_settings

logger = logging.getLogger(__name__)


class TrustpilotConnector(BaseConnector):
    """Reads reviews and posts replies via the Trustpilot Business API."""

    connector_name = "trustpilot"
    is_mock = False

    def __init__(
        self,
        api_key: str | None = None,
        api_secret: str | None = None,
        business_unit_id: str | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.trustpilot_api_key
        self.api_secret = api_secret if api_secret is not None else settings.trustpilot_api_secret
        self.business_unit_id = (
            business_unit_id if business_unit_id is not None else settings.trustpilot_business_unit_id
        )

    def is_configured(self) -> bool:
        return bool(
            self.api_key
            and self.business_unit_id
            and "your-trustpilot" not in self.api_key
            and "your-trustpilot" not in self.business_unit_id
        )

    def health_check(self) -> ConnectorHealth:
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail="Trustpilot API configured" if configured else "Trustpilot API key / businessUnitId not set",
        )

    def fetch_reviews(self, *, business_unit_id: str | None = None, per_page: int = 20) -> list[dict[str, Any]]:
        """Fetch recent Trustpilot reviews for a business unit."""
        buid = business_unit_id or self.business_unit_id
        url = f"https://api.trustpilot.com/v1/business-units/{buid}/reviews"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, params={"perPage": per_page}, headers={"apikey": self.api_key})
            resp.raise_for_status()
            data = resp.json()

        reviews: list[dict[str, Any]] = []
        for rev in data.get("reviews", []):
            company_reply = rev.get("companyReply") or {}
            reviews.append(
                {
                    "platform": "trustpilot",
                    "review_id": rev.get("id", ""),
                    "author": rev.get("consumer", {}).get("displayName", "Anonymous"),
                    "rating": int(rev.get("stars", 5)),
                    "title": rev.get("title", ""),
                    "comment": rev.get("text", ""),
                    "has_reply": bool(company_reply.get("text")),
                    "existing_reply": company_reply.get("text", ""),
                    "created_at": rev.get("createdAt", ""),
                    "mock": False,
                }
            )
        return reviews

    def fetch_data(self, *, business_unit_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if not self.is_configured():
            return {
                "configured": False,
                "mock": False,
                "reviews": [],
                "error": "Trustpilot API credentials not configured.",
            }
        try:
            reviews = self.fetch_reviews(business_unit_id=business_unit_id)
            return {"configured": True, "mock": False, "reviews": reviews, "errors": []}
        except Exception as exc:
            logger.warning("Trustpilot fetch failed: %s", exc)
            return {"configured": True, "mock": False, "reviews": [], "errors": [str(exc)]}

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Post an approved reply to a Trustpilot review."""
        if action_type != "review_reply" or payload.get("platform") != "trustpilot":
            return super().execute_action(action_type, payload)

        if not self.is_configured():
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message="Approved — apply manually (Trustpilot API credentials not configured).",
                data=payload,
            )

        review_id = payload.get("review_id", "")
        reply_text = payload.get("reply_text", "")
        url = f"https://api.trustpilot.com/v1/private/reviews/{review_id}/reply"

        try:
            # Trustpilot private reply endpoint expects an OAuth bearer token or apikey+secret flow
            headers = {"apikey": self.api_key}
            if payload.get("oauth_access_token"):
                headers["Authorization"] = f"Bearer {payload['oauth_access_token']}"
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(url, json={"message": reply_text}, headers=headers)
                resp.raise_for_status()
                body = resp.json()
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=False,
                external_id=review_id,
                message=f"Posted reply to Trustpilot review {review_id}.",
                data=body,
            )
        except Exception as exc:
            logger.error("Trustpilot review reply failed: %s", exc)
            return WriteResult(
                success=False,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message=f"Trustpilot reply API call failed ({exc}); apply manually.",
                data=payload,
            )
