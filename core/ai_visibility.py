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
from core.llm import DEFAULT_MODELS, record_ai_error, resolve_model
from db.database import get_db
from db.models import Customer, VisibilityAnswer, VisibilityPrompt

logger = logging.getLogger(__name__)

MAX_PROMPTS = 20
PASTED_ENGINES = ("ChatGPT", "Perplexity", "Gemini", "Claude", "Google AI Overviews", "Other")
API_ENGINES = {"openai": "OpenAI API", "anthropic": "Claude API", "gemini": "Gemini API"}
MAX_SEARCHES = 3  # per question, to hold the cost down
SEARCH_HINT = "Search the web before you recommend or compare companies or products."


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


def analyse(answer: str, names: list[str], domain: str, competitors: list[str],
            sources: list[dict[str, str]] | None = None) -> dict[str, Any]:
    def first(patterns: list[re.Pattern[str]]) -> int | None:
        hits = [m.start() for p in patterns if (m := p.search(answer))]
        return min(hits) if hits else None

    in_answer = bool(domain) and domain in answer.lower()
    cited = in_answer or bool(domain) and any(
        domain in f"{s.get('url', '')} {s.get('title', '')}".lower() for s in sources or [])
    brand_at = first([phrase_pattern(n) for n in names] + ([phrase_pattern(domain)] if domain else []))
    if brand_at is None and in_answer:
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
    return [{"id": pid, "label": label,
             "model": resolve_model(pid, model) if pid == provider else DEFAULT_MODELS[pid]}
            for pid, label in API_ENGINES.items() if keys[pid]]


def _unique_sources(sources: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}
    for s in sources:
        url = str(s.get("url") or "")
        if url.startswith(("http://", "https://")):
            seen.setdefault(url, {"url": url[:500], "title": str(s.get("title") or "")[:200]})
    return list(seen.values())[:15]


def _ask_openai(model: str, key: str, prompt: str) -> dict[str, Any]:
    from openai import OpenAI

    response = OpenAI(api_key=key, timeout=120).responses.create(
        model=model, input=prompt, instructions=SEARCH_HINT,
        tools=[{"type": "web_search"}], tool_choice="required")
    sources, searched = [], False
    for item in response.output:
        if item.type == "web_search_call":
            searched = True
        for part in getattr(item, "content", None) or []:
            for note in getattr(part, "annotations", None) or []:
                if note.type == "url_citation":
                    sources.append({"url": note.url, "title": note.title})
    return {"answer": response.output_text, "sources": sources, "searched": searched}


def _ask_anthropic(model: str, key: str, prompt: str) -> dict[str, Any]:
    import anthropic

    client = anthropic.Anthropic(api_key=key, timeout=120)
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    text, sources, searched = [], [], False
    for _ in range(3):  # a long search turn can pause and needs resuming
        response = client.messages.create(
            model=model, max_tokens=3000, system=SEARCH_HINT, messages=messages,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": MAX_SEARCHES}])
        for block in response.content:
            if block.type == "web_search_tool_result":
                searched = searched or isinstance(block.content, list)
            elif block.type == "text":
                text.append(block.text)
                for cite in block.citations or []:
                    sources.append({"url": getattr(cite, "url", ""), "title": getattr(cite, "title", "")})
        if response.stop_reason != "pause_turn":
            break
        messages = [*messages, {"role": "assistant", "content": response.content}]
    return {"answer": "".join(text), "sources": sources, "searched": searched}


def _ask_gemini(model: str, key: str, prompt: str) -> dict[str, Any]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=120_000))
    response = client.models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(system_instruction=SEARCH_HINT,
                                           tools=[types.Tool(google_search=types.GoogleSearch())]))
    candidate = response.candidates[0] if response.candidates else None
    grounding = getattr(candidate, "grounding_metadata", None)
    sources = [{"url": c.web.uri, "title": c.web.title}
               for c in getattr(grounding, "grounding_chunks", None) or [] if c.web]
    searched = bool(sources or getattr(grounding, "web_search_queries", None))
    return {"answer": response.text or "", "sources": sources, "searched": searched}


def _ask(engine: dict[str, str], prompt: str) -> dict[str, Any]:
    from core.llm import _get_llm_settings

    _, _, openai_key, anthropic_key, google_key = _get_llm_settings()
    if engine["id"] == "openai":
        return _ask_openai(engine["model"], openai_key, prompt)
    if engine["id"] == "anthropic":
        return _ask_anthropic(engine["model"], anthropic_key, prompt)
    return _ask_gemini(engine["model"], google_key, prompt)


def _store(customer_id: int, prompt: str, engine: str, source: str, answer: str, captured_at: datetime, *,
           sources: list[dict[str, str]] | None = None, searched: bool = False) -> dict[str, Any]:
    names, domain, competitors = _identity(customer_id)
    sources = _unique_sources(sources or [])
    result = analyse(answer, names, domain, competitors, sources)
    with get_db() as db:
        row = VisibilityAnswer(customer_id=customer_id, prompt_text=prompt[:500], engine=engine, source=source,
                               answer=answer[:20000], captured_at=captured_at, sources=sources,
                               web_search=searched, **result)
        db.add(row)
    return result


def last_asked(customer_id: int) -> datetime | None:
    """When the engines were last asked automatically with web search."""
    with get_db() as db:
        when = db.scalars(select(VisibilityAnswer.captured_at).where(
            VisibilityAnswer.customer_id == customer_id, VisibilityAnswer.source == "api",
            VisibilityAnswer.web_search.is_(True)).order_by(desc(VisibilityAnswer.captured_at)).limit(1)).first()
    return when.replace(tzinfo=timezone.utc) if when and when.tzinfo is None else when


def record_pasted(customer_id: int, prompt: str, engine: str, answer: str) -> dict[str, Any]:
    if engine not in PASTED_ENGINES:
        raise ValueError("Choose an engine from the list.")
    if not prompt.strip() or not answer.strip():
        raise ValueError("Enter both the question and the answer.")
    return _store(customer_id, prompt.strip(), engine, "pasted", answer.strip(), datetime.now(timezone.utc))


def run_tracking(customer_id: int, *, ask: Callable[[dict[str, str], str], Any] = _ask,
                 prompts: list[str] | None = None) -> dict[str, Any]:
    engines = configured_engines()
    if not engines:
        raise ValueError("No AI model key is set up. Add one in Admin, or paste answers below.")
    prompts = prompts or [p["text"] for p in list_prompts(customer_id)]
    if not prompts:
        raise ValueError("Add at least one question first.")

    def one(job: tuple[dict[str, str], str]) -> tuple[dict[str, str], str, dict[str, Any] | None, str]:
        engine, prompt = job
        try:
            reply = ask(engine, prompt)
            if isinstance(reply, str):
                reply = {"answer": reply}
            if not str(reply.get("answer") or "").strip():
                raise ValueError("The engine returned an empty answer.")
            return engine, prompt, reply, ""
        except Exception as exc:
            logger.warning("Visibility question failed on %s: %s", engine["id"], exc)
            record_ai_error(exc)
            return engine, prompt, None, f"{engine['label']}: {exc.__class__.__name__}"

    captured_at = datetime.now(timezone.utc)
    jobs = [(e, p) for e in engines for p in prompts]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, jobs))
    errors = [err for *_, reply, err in results if reply is None]
    for engine, prompt, reply, _ in results:
        if reply is not None:
            _store(customer_id, prompt, engine["label"], "api", reply["answer"], captured_at,
                   sources=reply.get("sources"), searched=bool(reply.get("searched")))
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
            "web_search": bool(r.web_search), "sources": r.sources or [],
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
