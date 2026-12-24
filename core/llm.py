"""Shared LLM client helper. Reads provider/key from agency_config DB first, falls back to .env."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from core.config import get_settings

logger = logging.getLogger(__name__)

DEFAULT_MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-sonnet-5-6", "gemini": "gemini-3.8-flash"}
_FAMILIES = {"openai": "gpt-", "anthropic": "claude-", "gemini": "gemini-"}
_SHUT_DOWN = ("claude-3-", "gemini-1.", "gemini-2.0-")  # the provider no longer answers these
_RETIRING = {"gpt-4o-mini": "14 January 2027", "gpt-4o": "14 January 2027",
             "gpt-4.1": "14 January 2027", "gpt-4.1-mini": "14 January 2027"}

# The last failed AI call in this process, so a silent fall back to template text is visible.
_last_error: dict[str, str] | None = None


def resolve_model(provider: str, model: str | None) -> str:
    """The model to call: the chosen one, unless it is blank, shut down or another provider's."""
    chosen = (model or "").strip()
    others = tuple(prefix for name, prefix in _FAMILIES.items() if name != provider)
    if not chosen or chosen.startswith(_SHUT_DOWN) or chosen.startswith(others):
        return DEFAULT_MODELS.get(provider, chosen)
    return chosen


def model_warning(provider: str, model: str | None) -> str:
    chosen = (model or "").strip()
    if provider not in DEFAULT_MODELS or not chosen:
        return ""
    used = resolve_model(provider, chosen)
    if used != chosen:
        return f"The model '{chosen}' cannot be used with this provider any more, so {used} is used instead."
    if chosen in _RETIRING:
        return f"{chosen} stops working on {_RETIRING[chosen]}. Set the Model field to {DEFAULT_MODELS[provider]}."
    return ""


def response_text(content: Any) -> str:
    """Plain text of a model reply; some models return a list of blocks."""
    if isinstance(content, list):
        return "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return str(content)


def record_ai_error(exc: Exception) -> None:
    global _last_error
    _last_error = {"at": datetime.now(timezone.utc).isoformat(),
                   "error": f"{exc.__class__.__name__}: {exc}"[:240]}


def clear_ai_error() -> None:
    global _last_error
    _last_error = None


def last_ai_error() -> dict[str, str] | None:
    return _last_error


def _get_llm_settings() -> tuple[str, str, str, str, str]:
    """Return (provider, model, openai_key, anthropic_key, google_key) merging DB config over .env."""
    settings = get_settings()
    try:
        from core.agency_config import get_agency_config
        provider = get_agency_config("llm_provider") or settings.llm_provider
        model    = get_agency_config("llm_model")    or settings.llm_model or ""
        oai_key  = get_agency_config("openai_api_key")    or settings.openai_api_key
        anth_key = get_agency_config("anthropic_api_key") or settings.anthropic_api_key
        goog_key = get_agency_config("google_api_key")    or settings.google_api_key
    except Exception:
        provider = settings.llm_provider
        model    = settings.llm_model or ""
        oai_key  = settings.openai_api_key
        anth_key = settings.anthropic_api_key
        goog_key = settings.google_api_key
    return provider.lower(), model, oai_key, anth_key, goog_key


def get_chat_model():
    """Return a configured LangChain chat model, or None if credentials are not set."""
    provider, model, oai_key, anth_key, goog_key = _get_llm_settings()

    if provider == "none":
        return None
    model = resolve_model(provider, model)

    # No temperature: current reasoning models reject sampling settings.
    if provider == "openai" and oai_key and not oai_key.startswith("sk-replace"):
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=model, api_key=oai_key)

    if provider == "anthropic" and anth_key:
        from langchain_anthropic import ChatAnthropic
        return ChatAnthropic(model=model, api_key=anth_key)

    if provider == "gemini" and goog_key:
        from langchain_google_genai import ChatGoogleGenerativeAI
        return ChatGoogleGenerativeAI(model=model, google_api_key=goog_key)

    return None


def generate_structured_text(
    *,
    system_prompt: str,
    user_prompt: str,
    fallback: dict[str, Any],
) -> dict[str, Any]:
    """Call the configured LLM requesting JSON output, falling back safely if unavailable."""
    try:
        model = get_chat_model()
        if model is None:
            return {**fallback, "llm_used": False}
        from langchain_core.messages import HumanMessage, SystemMessage

        resp = model.invoke([
            SystemMessage(content=system_prompt + "\nRespond strictly with valid JSON."),
            HumanMessage(content=user_prompt),
        ])
        cleaned = response_text(resp.content).strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 3:
                cleaned = "\n".join(lines[1:-1]).strip()
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            clear_ai_error()
            return {**parsed, "llm_used": True}
        record_ai_error(ValueError("The model did not return the expected format."))
    except Exception as exc:
        record_ai_error(exc)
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
        "model": resolve_model(provider, model),
        "configured": configured,
        "source": "db" if _db_has_llm_config() else "env",
        "warning": model_warning(provider, model) if configured else "",
        "last_error": last_ai_error(),
    }


def _db_has_llm_config() -> bool:
    try:
        from core.agency_config import get_agency_config
        return bool(get_agency_config("llm_provider") or get_agency_config("openai_api_key"))
    except Exception:
        return False
