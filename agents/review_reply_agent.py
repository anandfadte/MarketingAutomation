"""Review reply agent — drafts AI replies to unanswered reviews, sends for Telegram approval."""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import Any

from core.approval import PAUSED_MESSAGE, is_client_paused
from core.audit_log import log_event
from core.brand import block_message, brand_prompt, check_draft
from db.database import get_db
from db.models import CustomerIntegration, ReviewReplyProposal

logger = logging.getLogger(__name__)

_REPLY_SYSTEM = (
    "You are a professional customer success manager writing replies to online reviews on behalf of a business. "
    "Keep replies warm, professional, and concise (2-4 sentences). "
    "Acknowledge the customer's experience, apologise where warranted for low ratings, and invite them to reach out privately. "
    "Never be defensive. Use the customer's first name if available. "
    'Return JSON with one key, "reply", holding only the reply text.'
)


def _draft_reply(review: dict[str, Any], customer_name: str) -> str | None:
    """Use the configured LLM to draft a reply. Returns None on failure."""
    try:
        from core.llm import generate_structured_text
        rating = review.get("rating", 0)
        author = review.get("author", "the customer")
        text = review.get("comment") or review.get("review_text") or ""
        prompt = (
            f"Business name: {customer_name}\n"
            f"Platform: {review.get('platform', 'review site')}\n"
            f"Reviewer: {author}\n"
            f"Rating: {rating}/5\n"
            f"Review text: {text[:800]}\n\n"
            "Write a professional reply to this review."
        )
        rules = brand_prompt(review["customer_id"]) if review.get("customer_id") else ""
        result = generate_structured_text(
            system_prompt=_REPLY_SYSTEM + rules,
            user_prompt=prompt,
            fallback={"reply": ""},
        )
        return str(result.get("reply") or "").strip() or None
    except Exception as exc:
        logger.warning("LLM draft failed: %s", exc)
    return None


def _already_proposed(review_id: str, platform: str, customer_id: int, db) -> bool:
    """Return True if we've already created a proposal for this review."""
    return db.query(ReviewReplyProposal).filter_by(
        customer_id=customer_id,
        review_id=review_id,
        platform=platform,
    ).filter(ReviewReplyProposal.status.in_(["pending", "approved", "posted"])).first() is not None


def _send_telegram_draft(customer_name: str, proposal: ReviewReplyProposal) -> int | None:
    """Send the draft reply to Telegram for approval. Returns the Telegram message_id."""
    try:
        from connectors.telegram import TelegramApprovalConnector
        tg = TelegramApprovalConnector()
        if not tg.has_valid_bot_token() or not tg.chat_id:
            return None

        stars = "★" * proposal.review_rating + "☆" * (5 - proposal.review_rating)
        esc = html.escape
        msg = (
            f"📝 <b>Review Reply Draft</b> — {esc(customer_name)}\n"
            f"Platform: {proposal.platform.title()} | {stars}\n"
            f"Reviewer: {esc(proposal.review_author or '')}\n\n"
            f"<b>Their review:</b>\n<i>{esc(proposal.review_text[:300])}</i>\n\n"
            f"<b>Proposed reply:</b>\n{esc(proposal.draft_reply)}"
        )
        import asyncio
        from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Post Reply", callback_data=f"rrp:approve:{proposal.id}"),
                InlineKeyboardButton("❌ Skip", callback_data=f"rrp:reject:{proposal.id}"),
            ]
        ])

        async def _send():
            async with Bot(token=tg.bot_token) as bot:
                sent = await bot.send_message(
                    chat_id=tg.chat_id,
                    text=msg,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                return sent.message_id

        return asyncio.run(_send())
    except Exception as exc:
        logger.warning("Telegram send for review reply failed: %s", exc)
        return None


def process_customer_reviews(customer_id: int, customer_name: str, *, rep: dict | None = None) -> int:
    """
    Fetch unanswered reviews, draft LLM replies, create proposals, send to Telegram.
    Returns the number of new proposals created.
    """
    created = 0
    try:
        from core.reputation import build_reputation_data
        rep = rep or build_reputation_data(customer_id)
    except Exception as exc:
        logger.warning("Could not fetch reputation for customer %d: %s", customer_id, exc)
        return 0
    from core.approval import already_drafted
    drafted = {target for action, target in already_drafted(customer_id) if action == "review_reply"}

    with get_db() as db:
        for platform_key in ("trustpilot", "google"):
            platform_data = rep.get(platform_key, {})
            if not platform_data.get("configured"):
                continue
            reviews = platform_data.get("reviews", [])
            # Focus on unanswered reviews, rating ≤ 3 first, then 4–5
            unanswered = [r for r in reviews if not r.get("has_reply")]
            unanswered.sort(key=lambda r: r.get("rating", 5))  # low ratings first

            for review in unanswered[:3]:  # max 3 per platform per run
                review_id = str(review.get("id") or review.get("review_id") or "")
                if not review_id:
                    continue
                if review_id in drafted or _already_proposed(review_id, platform_key, customer_id, db):
                    continue

                draft = _draft_reply(
                    {**review, "platform": platform_key, "customer_id": customer_id},
                    customer_name,
                )
                if not draft:
                    draft = (
                        f"Thank you for your feedback, {review.get('author', '')}. "
                        "We appreciate you taking the time to share your experience. "
                        "Please reach out to us directly so we can make this right."
                    )

                proposal = ReviewReplyProposal(
                    customer_id=customer_id,
                    platform=platform_key,
                    review_id=review_id,
                    review_author=review.get("author", ""),
                    review_rating=review.get("rating", 0),
                    review_text=(review.get("comment") or review.get("review_text") or "")[:1000],
                    draft_reply=draft,
                    status="pending",
                )
                db.add(proposal)
                db.flush()  # get proposal.id before Telegram send

                msg_id = _send_telegram_draft(customer_name, proposal)
                if msg_id:
                    proposal.telegram_message_id = msg_id

                db.commit()
                created += 1
                logger.info("Review reply proposal created: %s (%s)", proposal.id, platform_key)

    return created


def review_reply_block_reason(callback_data: str) -> str | None:
    """Why this approval must wait (client paused or brand rule broken), or None."""
    parts = callback_data.split(":", 2)
    if len(parts) != 3 or parts[:2] != ["rrp", "approve"]:
        return None
    with get_db() as db:
        proposal = db.get(ReviewReplyProposal, parts[2])
        if proposal is None or proposal.status != "pending":
            return None
        customer_id, draft = proposal.customer_id, proposal.draft_reply
    if is_client_paused(f"customer-{customer_id}", "reputation", customer_id=customer_id):
        return PAUSED_MESSAGE
    result = check_draft(customer_id, {"review_reply": draft})
    if result["status"] != "blocked":
        return None
    message = block_message(result)
    log_event(
        event_type="guardrail_blocked",
        customer_id=customer_id,
        client_id=f"customer-{customer_id}",
        agent_name="review_reply_agent",
        proposal_id=parts[2],
        actor="human",
        summary=f"Review reply stopped. {message}",
        details={"violations": result["violations"]},
    )
    return message


def review_reply_on_hold(callback_data: str) -> bool:
    return review_reply_block_reason(callback_data) is not None


def handle_telegram_callback(callback_data: str, customer_id_hint: int | None = None) -> bool:
    """
    Handle Telegram callback_data of form 'rrp:approve:{id}' or 'rrp:reject:{id}'.
    Returns True if handled, False if not a review reply callback.
    """
    if not callback_data.startswith("rrp:"):
        return False
    parts = callback_data.split(":", 2)
    if len(parts) != 3:
        return False
    _, action, proposal_id = parts
    if review_reply_on_hold(callback_data):
        logger.info("Review reply %s stays pending: approval is on hold.", proposal_id)
        return True

    with get_db() as db:
        proposal = db.get(ReviewReplyProposal, proposal_id)
        if not proposal:
            return True
        if proposal.status != "pending":
            return True

        if action == "approve":
            proposal.status = "approved"
            db.commit()
            _attempt_post_reply(proposal, db)
        else:
            proposal.status = "rejected"
            db.commit()
        logger.info("Review reply proposal %s → %s", proposal_id, action)
    return True


def _attempt_post_reply(proposal: ReviewReplyProposal, db) -> None:
    """Try to post the approved reply via the platform API."""
    try:
        if proposal.platform == "trustpilot":
            _post_trustpilot_reply(proposal, db)
        elif proposal.platform == "google":
            _post_gbp_reply(proposal, db)
    except Exception as exc:
        logger.warning("Post reply failed for %s: %s", proposal.id, exc)
        proposal.status = "failed"
        db.commit()


def _post_trustpilot_reply(proposal: ReviewReplyProposal, db) -> None:
    import requests as http_req
    from core.customers import build_customer_connectors
    tp = build_customer_connectors(proposal.customer_id)["trustpilot"]
    api_key, api_secret, business_unit_id = tp.api_key, tp.api_secret, tp.business_unit_id
    if not all([api_key, api_secret, business_unit_id]):
        logger.info("Trustpilot credentials incomplete — reply marked approved but not posted")
        return

    # Get access token
    import base64
    creds = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
    token_resp = http_req.post(
        "https://api.trustpilot.com/v1/oauth/oauth-business-users-for-applications/accesstoken",
        headers={"Authorization": f"Basic {creds}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials"},
        timeout=10,
    )
    access_token = token_resp.json().get("access_token")
    if not access_token:
        raise RuntimeError(f"Trustpilot did not issue an access token (HTTP {token_resp.status_code}).")

    resp = http_req.post(
        f"https://api.trustpilot.com/v1/private/business-units/{business_unit_id}/reviews/{proposal.review_id}/reply",
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        json={"message": proposal.draft_reply},
        timeout=10,
    )
    if resp.status_code in (200, 201):
        proposal.status = "posted"
        proposal.posted_at = datetime.now(timezone.utc)
        db.commit()
        logger.info("Trustpilot reply posted for review %s", proposal.review_id)
    else:
        raise RuntimeError(f"Trustpilot rejected the reply (HTTP {resp.status_code}): {resp.text[:200]}")


def _post_gbp_reply(proposal: ReviewReplyProposal, db) -> None:
    from core.customers import build_customer_connectors
    gbp = build_customer_connectors(proposal.customer_id)["gbp"]
    result = gbp.execute_action(
        "review_reply",
        {"platform": "google_business_profile", "review_id": proposal.review_id, "reply_text": proposal.draft_reply},
    )
    if result.manual_required and result.success:
        logger.info("GBP credentials incomplete — reply marked approved but not posted")
        return
    if not result.success:
        raise RuntimeError(result.message)
    proposal.status = "posted"
    proposal.posted_at = datetime.now(timezone.utc)
    db.commit()
    logger.info("GBP reply posted for review %s", proposal.review_id)


def review_reply_outcome(proposal_id: str) -> str:
    """One line telling the approver what actually happened to a reply."""
    with get_db() as db:
        proposal = db.get(ReviewReplyProposal, proposal_id)
        status = proposal.status if proposal else None
    return {
        "posted": "Reply posted ✅",
        "approved": "Approved. Not posted automatically, please post it by hand.",
        "rejected": "Skipped ✗",
        "failed": "Posting failed ⚠️ Please post it by hand.",
    }.get(status or "", "This reply draft no longer exists.")


def run_review_reply_check_for_all_customers() -> None:
    """Scheduled job: scan all active customers for unanswered reviews and queue draft replies."""
    from core.customers import list_customers
    customers = list_customers()
    for c in customers:
        if c.get("status") != "active":
            continue
        try:
            count = process_customer_reviews(c["id"], c["name"])
            if count:
                logger.info("Created %d review reply proposals for %s", count, c["name"])
        except Exception as exc:
            logger.warning("Review reply check failed for customer %d: %s", c["id"], exc)
