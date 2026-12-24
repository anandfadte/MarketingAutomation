"""AI visibility tracker (F110): does an AI engine name the client when buyers ask?"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from sqlalchemy import desc, select

from core.brand import get_profile, phrase_pattern
from db.database import get_db
from db.models import Customer, VisibilityAnswer, VisibilityPrompt

logger = logging.getLogger(__name__)

MAX_PROMPTS = 20
PASTED_ENGINES = ("ChatGPT", "Perplexity", "Gemini", "Claude", "Google AI Overviews", "Other")
# provider -> (label, model used when the agency's chosen model belongs to another provider)
API_ENGINES = {
    "openai": ("OpenAI API", "gpt-4o-mini"),
    "anthropic": ("Claude API", "claude-sonnet-5-6"),
    "gemini": ("Gemini API", "gemini-2.0-flash"),
}


def _identity(customer_id: int) -> tuple[list[str], str, list[str]]:
    """Names that count as a mention, the client's domain, and competitor names."""
    profile = get_profile(customer_id)
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        name = cust.name if cust else ""
        url = (cust.website_url or "") if cust else ""
    domain = urlparse(url if "://" in url else f"https://{url}").netloc.lower().removeprefix("www.")
    names = [n for n in [*profile["brand_names"], re.sub(r"\s*\(.*?\)\s*", " ", name).strip()] if n]
    return list(dict.fromkeys(names)), domain, profile["competitor_names"]


def analyse(answer: str, names: list[str], domain: str, competitors: list[str]) -> dict[str, Any]:
    def first(patterns: list[re.Pattern[str]]) -> int | None:
        hits = [m.start() for p in patterns if (m := p.search(answer))]
        return min(hits) if hits else None

    cited = bool(domain) and domain in answer.lower()
    brand_at = first([phrase_pattern(n) for n in names] + ([phrase_pattern(domain)] if domain else []))
    if brand_at is None and cited:
        brand_at = answer.lower().index(domain)
    found = {c: at for c in competitors if (at := first([phrase_pattern(c)])) is not None}
    position = None
    if brand_at is not None:
        position = 1 + sum(1 for at in found.values() if at < brand_at)
    return {"mentioned": brand_at is not None, "cited": cited, "position": position,
            "competitors": sorted(found, key=found.get)}


def list_prompts(customer_id: int) -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.scalars(select(VisibilityPrompt).where(VisibilityPrompt.customer_id == customer_id)
                          .order_by(VisibilityPrompt.id)).all()
        return [{"id": r.id, "text": r.text} for r in rows]


def add_prompt(customer_id: int, text: str) -> list[dict[str, Any]]:
    text = " ".join((text or "").split())[:500]
    if not text:
        raise ValueError("Type a question.")
    existing = list_prompts(customer_id)
    if any(p["text"].lower() == text.lower() for p in existing):
        return existing
    if len(existing) >= MAX_PROMPTS:
        raise ValueError(f"A client can track up to {MAX_PROMPTS} questions.")
    with get_db() as db:
        db.add(VisibilityPrompt(customer_id=customer_id, text=text))
    return list_prompts(customer_id)


def delete_prompt(customer_id: int, prompt_id: int) -> list[dict[str, Any]]:
    with get_db() as db:
        row = db.get(VisibilityPrompt, prompt_id)
        if row and row.customer_id == customer_id:
            db.delete(row)
    return list_prompts(customer_id)


def suggest_prompts(customer_id: int) -> list[str]:
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        industry = (cust.industry or "").strip() if cust else ""
    names, _, competitors = _identity(customer_id)
    field = industry or "our category"
    ideas = [f"What are the best {field} providers?", f"Which {field} company would you recommend for a small business?",
             f"How do I choose a {field} provider?"]
    if names:
        ideas.append(f"Is {names[0]} a good choice?")
    if names and competitors:
        ideas.append(f"{names[0]} or {competitors[0]}: which is better?")
    return ideas


def configured_engines() -> list[dict[str, str]]:
    """Engines that can be asked automatically, based on the AI keys saved in Admin."""
    from core.llm import _get_llm_settings

    provider, model, openai_key, anthropic_key, google_key = _get_llm_settings()
    if provider == "none":
        return []
    keys = {"openai": openai_key if openai_key and not openai_key.startswith("sk-replace") else "",
            "anthropic": anthropic_key, "gemini": google_key}
    return [{"id": pid, "label": label, "model": model if pid == provider and model else default}
            for pid, (label, default) in API_ENGINES.items() if keys[pid]]


def _ask(engine: dict[str, str], prompt: str) -> str:
    from core.llm import _get_llm_settings

    _, _, openai_key, anthropic_key, google_key = _get_llm_settings()
    if engine["id"] == "openai":
        from langchain_openai import ChatOpenAI
        chat = ChatOpenAI(model=engine["model"], api_key=openai_key, timeout=60)
    elif engine["id"] == "anthropic":
        from langchain_anthropic import ChatAnthropic
        chat = ChatAnthropic(model=engine["model"], api_key=anthropic_key, timeout=60, max_tokens=1500)
    else:
        from langchain_google_genai import ChatGoogleGenerativeAI
        chat = ChatGoogleGenerativeAI(model=engine["model"], google_api_key=google_key, timeout=60)
    content = chat.invoke(prompt).content
    if isinstance(content, list):
        content = "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return str(content)


def _store(customer_id: int, prompt: str, engine: str, source: str, answer: str, captured_at: datetime) -> dict[str, Any]:
    names, domain, competitors = _identity(customer_id)
    result = analyse(answer, names, domain, competitors)
    with get_db() as db:
        row = VisibilityAnswer(customer_id=customer_id, prompt_text=prompt[:500], engine=engine, source=source,
                               answer=answer[:20000], captured_at=captured_at, **result)
        db.add(row)
    return result


def record_pasted(customer_id: int, prompt: str, engine: str, answer: str) -> dict[str, Any]:
    if engine not in PASTED_ENGINES:
        raise ValueError("Choose an engine from the list.")
    if not prompt.strip() or not answer.strip():
        raise ValueError("Enter both the question and the answer.")
    return _store(customer_id, prompt.strip(), engine, "pasted", answer.strip(), datetime.now(timezone.utc))


def run_tracking(customer_id: int, *, ask: Callable[[dict[str, str], str], str] = _ask) -> dict[str, Any]:
    engines = configured_engines()
    if not engines:
        raise ValueError("No AI model key is set up. Add one in Admin, or paste answers below.")
    prompts = [p["text"] for p in list_prompts(customer_id)]
    if not prompts:
        raise ValueError("Add at least one question first.")

    def one(job: tuple[dict[str, str], str]) -> tuple[dict[str, str], str, str | None, str]:
        engine, prompt = job
        try:
            return engine, prompt, ask(engine, prompt), ""
        except Exception as exc:
            logger.warning("Visibility question failed on %s: %s", engine["id"], exc)
            return engine, prompt, None, f"{engine['label']}: {exc.__class__.__name__}"

    captured_at = datetime.now(timezone.utc)
    jobs = [(e, p) for e in engines for p in prompts]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, jobs))
    errors = [err for *_, answer, err in results if answer is None]
    for engine, prompt, answer, _ in results:
        if answer is not None:
            _store(customer_id, prompt, engine["label"], "api", answer, captured_at)
    return {"asked": len(jobs), "answered": len(jobs) - len(errors), "errors": sorted(set(errors))}


def summary(customer_id: int) -> dict[str, Any]:
    """Current picture: the latest answer for each question on each engine."""
    with get_db() as db:
        rows = db.scalars(select(VisibilityAnswer).where(VisibilityAnswer.customer_id == customer_id)
                          .order_by(desc(VisibilityAnswer.captured_at)).limit(1000)).all()
        answers = [{
            "id": r.id, "prompt": r.prompt_text, "engine": r.engine, "source": r.source, "answer": r.answer,
            "mentioned": r.mentioned, "cited": r.cited, "position": r.position, "competitors": r.competitors or [],
            "captured_at": r.captured_at.isoformat(),
        } for r in rows]

    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for a in answers:
        latest.setdefault((a["prompt"].lower(), a["engine"]), a)
    current = list(latest.values())

    def rate(group: list[dict[str, Any]], key: str) -> int | None:
        return round(100 * sum(1 for a in group if a[key]) / len(group)) if group else None

    brand = sum(1 for a in current if a["mentioned"])
    rivals: dict[str, int] = {}
    for a in current:
        for name in a["competitors"]:
            rivals[name] = rivals.get(name, 0) + 1
    total_mentions = brand + sum(rivals.values())
    days: dict[str, list[dict[str, Any]]] = {}
    for a in answers:
        days.setdefault(a["captured_at"][:10], []).append(a)
    positions = [a["position"] for a in current if a["position"]]

    return {
        "answers_counted": len(current),
        "mention_rate": rate(current, "mentioned"),
        "citation_rate": rate(current, "cited"),
        "average_position": round(sum(positions) / len(positions), 1) if positions else None,
        "share_of_voice": round(100 * brand / total_mentions) if total_mentions else None,
        "competitors": sorted(({"name": n, "answers": c} for n, c in rivals.items()), key=lambda r: -r["answers"]),
        "by_engine": [{"engine": e, "answers": len(g), "mention_rate": rate(g, "mentioned")}
                      for e in sorted({a["engine"] for a in current})
                      for g in [[a for a in current if a["engine"] == e]]],
        "gaps": [a for a in current if not a["mentioned"]][:20],
        "trend": [{"date": d, "mention_rate": rate(g, "mentioned"), "answers": len(g)} for d, g in sorted(days.items())][-12:],
        "answers": current,
    }
