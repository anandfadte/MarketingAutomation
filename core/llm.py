"""Shared LLM client helper. Reads provider/key from agency_config DB first, falls back to .env."""

from __future__ import annotations

import json
import logging
from typing import Any

from core.config import get_settings

logger = logging.getLogger(__name__)


def _get_llm_settings() -> tuple[str, str, str, str, str]:
    """Return (provider, model, openai_key, anthropic_key, google_key) merging DB config over .env."""
    settings = get_settings()
    try:
        from core.agency_config import get_agency_config
        provider = get_agency_config("llm_provider") or settings.llm_provider
        model    = get_agency_config("llm_model")    or settings.llm_model or "gpt-4o-mini"
        oai_key  = get_agency_config("openai_api_key")    or settings.openai_api_key
        anth_key = get_agency_config("anthropic_api_key") or settings.anthropic_api_key
        goog_key = get_agency_config("google_api_key")    or settings.google_api_key
    except Exception:
        provider = settings.llm_provider
        model    = settings.llm_model or "gpt-4o-mini"
        oai_key  = settings.openai_api_key
        anth_key = settings.anthropic_api_key
        goog_key = settings.google_api_key
    return provider.lower(), model, oai_key, anth_key, goog_key


def get_chat_model():
    """Return a configured LangChain chat model, or None if credentials are not set."""
    provider, model, oai_key, anth_key, goog_key = _get_llm_settings()

    if provider == "none":
        return None

    if provider == "openai" and oai_key and not oai_key.startswith("sk-replace"):
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=model, api_key=oai_key, temperature=0.3)

    if provider == "anthropic" and anth_key:
        from langchain_anthropic import ChatAnthropic
        return ChatAnthropic(model=model or "claude-3-5-sonnet-latest", api_key=anth_key, temperature=0.3)

    if provider == "gemini" and goog_key:
        from langchain_google_genai import ChatGoogleGenerativeAI
        return ChatGoogleGenerativeAI(model=model or "gemini-2.0-flash", google_api_key=goog_key, temperature=0.3)

    return None


def generate_structured_text(
    *,
    system_prompt: str,
    user_prompt: str,
    fallback: dict[str, Any],
) -> dict[str, Any]:
    """Call the configured LLM requesting JSON output, falling back safely if unavailable."""
    model = get_chat_model()
    if model is None:
        return {**fallback, "llm_used": False}

    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        resp = model.invoke([
            SystemMessage(content=system_prompt + "\nRespond strictly with valid JSON."),
            HumanMessage(content=user_prompt),
        ])
        content = resp.content if isinstance(resp.content, str) else str(resp.content)
        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 3:
                cleaned = "\n".join(lines[1:-1]).strip()
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return {**parsed, "llm_used": True}
    except Exception as exc:
        logger.warning("LLM call failed (%s); using deterministic fallback.", exc)

    return {**fallback, "llm_used": False}


def llm_status() -> dict[str, Any]:
    """Return the current LLM configuration status (safe to expose in admin UI)."""
    provider, model, oai_key, anth_key, goog_key = _get_llm_settings()
    configured = (
        (provider == "openai"    and bool(oai_key)  and not oai_key.startswith("sk-replace")) or
        (provider == "anthropic" and bool(anth_key)) or
        (provider == "gemini"    and bool(goog_key))
    )
    return {
        "provider": provider,
        "model": model,
        "configured": configured,
        "source": "db" if _db_has_llm_config() else "env",
    }


def _db_has_llm_config() -> bool:
    try:
        from core.agency_config import get_agency_config
        return bool(get_agency_config("llm_provider") or get_agency_config("openai_api_key"))
    except Exception:
        return False
