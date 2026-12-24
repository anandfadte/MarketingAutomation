"""Reviews and scores for one customer, shared by the dashboard, KPI snapshots and the review-reply agent."""

from __future__ import annotations

from typing import Any

from core.customers import build_customer_connectors, get_customer


def _platform_block(fetch) -> dict[str, Any]:
    try:
        reviews = fetch()
    except Exception as exc:
        return {"configured": True, "reviews": [], "score": None, "error": str(exc)}
    scores = [r["rating"] for r in reviews if r.get("rating")]
    return {
        "configured": True,
        "reviews": reviews[:10],
        "score": round(sum(scores) / len(scores), 2) if scores else None,
        "total_fetched": len(reviews),
    }


def build_reputation_data(customer_id: int) -> dict[str, Any]:
    """Unified Trustpilot + Google Business Profile data, using only this customer's own credentials."""
    cust = get_customer(customer_id)
    if cust is None:
        raise KeyError(f"Customer {customer_id} not found.")
    bundle = build_customer_connectors(customer_id)
    trustpilot, gbp = bundle["trustpilot"], bundle["gbp"]

    result: dict[str, Any] = {
        "customer_id": customer_id,
        "customer_name": cust["name"],
        "trustpilot": {"configured": False, "reviews": [], "score": None},
        "google": {"configured": False, "reviews": [], "score": None},
    }
    if trustpilot.is_configured():
        result["trustpilot"] = _platform_block(trustpilot.fetch_reviews)
    if gbp.is_configured():
        result["google"] = _platform_block(gbp.fetch_reviews)

    reviews = result["trustpilot"]["reviews"] + result["google"]["reviews"]
    scores = [r["rating"] for r in reviews if r.get("rating")]
    result["combined_score"] = round(sum(scores) / len(scores), 2) if scores else None
    result["total_reviews"] = len(reviews)
    result["unanswered_count"] = sum(1 for r in reviews if not r.get("has_reply"))
    result["low_rating_count"] = sum(1 for r in reviews if r.get("rating", 5) <= 3)
    return result
