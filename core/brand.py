"""Brand guardrails (F120): per-client rules that drafts must pass before they can be approved."""

from __future__ import annotations

import re
from typing import Any

from db.database import get_db
from db.models import BrandProfile

LIST_FIELDS = ("brand_names", "competitor_names", "banned_phrases", "caution_phrases")

RISKY_CLAIMS = (
    (r"\bguarantee[ds]?\b", "guarantee"),
    (r"(?<!\w)#\s?1(?!\w)", "#1"),
    (r"\b(no\.?\s?1|number one)\b", "number one"),
    (r"\brisk[- ]free\b", "risk-free"),
    (r"(?<!\w)100\s?%", "100%"),
    (r"\b(cheapest|lowest price)\b", "cheapest / lowest price"),
    (r"\b(cures?|miracle)\b", "cure / miracle"),
)

# Fields that are addresses or settings, not words a reader will see.
_SKIP_KEYS = {"url", "path", "platform", "rating", "status",
              # search words and account names used inside the ad platform; no reader ever sees them
              "negative_keywords", "keywords_to_add", "change"}
UNCONFIRMED = "[CONFIRM"  # marks a fact a draft needs that nobody has supplied


def get_profile(customer_id: int) -> dict[str, Any]:
    with get_db() as db:
        row = db.get(BrandProfile, customer_id)
        return {
            "customer_id": customer_id,
            "tone": row.tone if row else "",
            "audience": row.audience if row else "",
            **{f: list(getattr(row, f) or []) if row else [] for f in LIST_FIELDS},
            "block_risky_claims": bool(row.block_risky_claims) if row else True,
        }


def save_profile(customer_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    with get_db() as db:
        row = db.get(BrandProfile, customer_id)
        if row is None:
            row = BrandProfile(customer_id=customer_id)
            db.add(row)
        for key in ("tone", "audience"):
            if key in updates:
                setattr(row, key, str(updates[key] or "").strip()[:2000])
        for key in LIST_FIELDS:
            if key in updates:
                items = (str(v).strip()[:120] for v in updates[key] or [])
                setattr(row, key, list(dict.fromkeys(v for v in items if v))[:100])
        if "block_risky_claims" in updates:
            row.block_risky_claims = bool(updates["block_risky_claims"])
    return get_profile(customer_id)


def phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Case-insensitive whole-word match that also works for phrases ending in symbols."""
    return re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)", re.IGNORECASE)


def draft_texts(after_state: dict[str, Any] | None) -> dict[str, str]:
    """The reader-facing strings inside a proposal."""
    texts: dict[str, str] = {}
    for key, value in (after_state or {}).items():
        if key in _SKIP_KEYS or key.endswith(("_id", "_url")):
            continue
        if isinstance(value, list):
            value = "\n".join(v for v in value if isinstance(v, str))
        if isinstance(value, str) and value.strip() and not value.strip().startswith(("http://", "https://")):
            texts[key] = value
    return texts


def check_texts(texts: dict[str, str], profile: dict[str, Any]) -> dict[str, Any]:
    violations: list[dict[str, str]] = []

    def add(field: str, rule: str, phrase: str, severity: str) -> None:
        violations.append({"field": field, "rule": rule, "phrase": phrase, "severity": severity})

    for field, text in texts.items():
        if UNCONFIRMED in text:
            add(field, "Fact still to be filled in", "[CONFIRM]", "block")
        for phrase in profile.get("banned_phrases", []):
            if phrase_pattern(phrase).search(text):
                add(field, "Banned phrase", phrase, "block")
        for name in profile.get("competitor_names", []):
            if phrase_pattern(name).search(text):
                add(field, "Names a competitor", name, "block")
        if profile.get("block_risky_claims", True):
            for pattern, label in RISKY_CLAIMS:
                if re.search(pattern, text, re.IGNORECASE):
                    add(field, "Claim that needs proof", label, "block")
        for phrase in profile.get("caution_phrases", []):
            if phrase_pattern(phrase).search(text):
                add(field, "Use with care", phrase, "warn")
        limit = 60 if "title" in field else 160 if "description" in field else None
        if limit and len(text) > limit:
            add(field, f"Longer than {limit} characters", f"{len(text)} characters", "warn")

    blocked = any(v["severity"] == "block" for v in violations)
    return {"status": "blocked" if blocked else "warn" if violations else "pass", "violations": violations}


def check_draft(customer_id: int, after_state: dict[str, Any] | None) -> dict[str, Any]:
    return check_texts(draft_texts(after_state), get_profile(customer_id))


def block_message(result: dict[str, Any]) -> str:
    if all(v["phrase"] == "[CONFIRM]" for v in result["violations"] if v["severity"] == "block"):
        return "Fill in the facts marked [CONFIRM], then approve."
    found = ", ".join(dict.fromkeys(f"'{v['phrase']}'" for v in result["violations"] if v["severity"] == "block"))
    return f"Brand guardrail: the draft uses {found}. Edit the text, then approve."


def brand_prompt(customer_id: int) -> str:
    """Extra instructions for AI drafting so drafts follow the rules from the start."""
    p = get_profile(customer_id)
    lines = []
    if p["tone"]:
        lines.append(f"Brand tone: {p['tone']}")
    if p["audience"]:
        lines.append(f"Audience: {p['audience']}")
    avoid = p["banned_phrases"] + p["competitor_names"]
    if avoid:
        lines.append(f"Never use these words or names: {', '.join(avoid)}")
    if p["block_risky_claims"]:
        lines.append("Do not promise guarantees, rankings, cures or lowest prices.")
    return ("\n" + "\n".join(lines)) if lines else ""
