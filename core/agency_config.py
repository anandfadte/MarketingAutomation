"""Agency-wide configuration helpers. DB values override .env for LLM, Telegram, SMTP, and branding."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Keys that contain sensitive values and must be stored encrypted
SECRET_KEYS = {
    "openai_api_key",
    "anthropic_api_key",
    "google_api_key",
    "telegram_bot_token",
    "smtp_password",
    "semrush_api_key",
    "ahrefs_api_key",
    "google_oauth_client_secret",
    "google_ads_refresh_token",
}

# All recognised agency config keys with their defaults and labels
SCHEMA: dict[str, dict[str, Any]] = {
    # LLM
    "llm_provider":       {"default": "none",        "secret": False, "label": "LLM Provider"},
    "llm_model":          {"default": "",             "secret": False, "label": "LLM Model"},
    "agent_schedule":     {"default": "on",           "secret": False, "label": "Morning agent run"},
    "openai_api_key":     {"default": "",             "secret": True,  "label": "OpenAI API Key"},
    "anthropic_api_key":  {"default": "",             "secret": True,  "label": "Anthropic API Key"},
    "google_api_key":     {"default": "",             "secret": True,  "label": "Google / Gemini API Key"},
    # Telegram
    "telegram_bot_token":    {"default": "",          "secret": True,  "label": "Telegram Bot Token"},
    "telegram_chat_id":      {"default": "",          "secret": False, "label": "Telegram Chat ID"},
    "telegram_use_polling":  {"default": "false",     "secret": False, "label": "Use Polling (vs Webhook)"},
    "telegram_webhook_url":  {"default": "",          "secret": False, "label": "Telegram Webhook URL"},
    # SMTP / Email
    "smtp_host":          {"default": "",             "secret": False, "label": "SMTP Host"},
    "smtp_port":          {"default": "587",          "secret": False, "label": "SMTP Port"},
    "smtp_user":          {"default": "",             "secret": False, "label": "SMTP Username"},
    "smtp_password":      {"default": "",             "secret": True,  "label": "SMTP Password"},
    "smtp_from_email":    {"default": "",             "secret": False, "label": "From Email Address"},
    # SEO Providers (shared agency keys; per-customer domain set in customer settings)
    "semrush_api_key":    {"default": "",             "secret": True,  "label": "SEMrush API Key"},
    "ahrefs_api_key":     {"default": "",             "secret": True,  "label": "Ahrefs API Key"},
    "seo_provider":       {"default": "semrush",      "secret": False, "label": "Active SEO Provider"},
    # Google OAuth app (agency-wide; connects each customer's Google account)
    "google_oauth_client_id":     {"default": "", "secret": False, "label": "Google OAuth Client ID"},
    "google_oauth_client_secret": {"default": "", "secret": True,  "label": "Google OAuth Client Secret"},
    # Google Ads: one agency sign-in that can see every client account
    "google_ads_refresh_token":   {"default": "", "secret": True,  "label": "Google Ads connection"},
    "google_ads_connected_at":    {"default": "", "secret": False, "label": "Google Ads connected at"},
    # Branding
    "app_name":           {"default": "",             "secret": False, "label": "Application Name"},
    "agency_name":        {"default": "",             "secret": False, "label": "Agency Name"},
    "app_base_url":       {"default": "",             "secret": False, "label": "Public App URL"},
}


def _fernet():
    """Return a Fernet instance using the credentials encryption key, or None if unavailable."""
    try:
        from core.config import get_settings
        from cryptography.fernet import Fernet

        key = get_settings().credentials_encryption_key
        if not key:
            return None
        return Fernet(key.encode() if isinstance(key, str) else key)
    except Exception:
        return None


def get_agency_config(key: str, default: str = "") -> str:
    """Read one config value. DB row takes precedence over default."""
    try:
        from db.database import get_db
        from db.models import AgencyConfig

        with get_db() as db:
            row = db.get(AgencyConfig, key)
            if row is None or row.value == "":
                return default
            if row.is_secret:
                f = _fernet()
                if f:
                    try:
                        return f.decrypt(row.value.encode()).decode()
                    except Exception:
                        return ""
            return row.value
    except Exception as exc:
        logger.debug("agency_config read error for %s: %s", key, exc)
        return default


def get_config_value(key: str) -> str:
    """Resolve one config value: DB row, else the .env setting of the same name, else the schema default."""
    value = get_agency_config(key)
    if value:
        return value
    try:
        from core.config import get_settings

        env_val = getattr(get_settings(), key, "")
        if env_val not in (None, ""):
            return str(env_val)
    except Exception:
        pass
    return SCHEMA.get(key, {}).get("default", "")


def set_agency_config(key: str, value: str) -> None:
    """Write one config value to DB, encrypting it if it is a secret key."""
    is_secret = key in SECRET_KEYS
    stored = value
    if is_secret and value and not value.startswith("••••"):
        f = _fernet()
        if f:
            stored = f.encrypt(value.encode()).decode()

    label = SCHEMA.get(key, {}).get("label", key)

    try:
        from db.database import get_db
        from db.models import AgencyConfig

        with get_db() as db:
            row = db.get(AgencyConfig, key)
            if row is None:
                row = AgencyConfig(key=key, value=stored, is_secret=is_secret, label=label)
                db.add(row)
            else:
                if is_secret and value.startswith("••••"):
                    # Masked placeholder — do not overwrite
                    return
                row.value = stored
                row.is_secret = is_secret
                row.label = label
    except Exception as exc:
        logger.error("agency_config write error for %s: %s", key, exc)


def get_all_agency_config() -> dict[str, Any]:
    """Return all configured values as a dict, masking secrets."""
    result: dict[str, Any] = {}

    # Start from schema defaults
    for key, meta in SCHEMA.items():
        if meta["secret"]:
            result[key] = ""
            result[f"{key}_configured"] = False
        else:
            result[key] = meta["default"]

    # Overlay with DB rows
    try:
        from db.database import get_db
        from db.models import AgencyConfig

        with get_db() as db:
            rows = db.query(AgencyConfig).all()
            for row in rows:
                if row.is_secret:
                    result[row.key] = "••••••••" if row.value else ""
                    result[f"{row.key}_configured"] = bool(row.value)
                else:
                    result[row.key] = row.value
    except Exception as exc:
        logger.warning("agency_config read-all error: %s", exc)

    return result


def save_agency_config_bulk(payload: dict[str, str]) -> None:
    """Write multiple config values in one call."""
    for key, value in payload.items():
        if key in SCHEMA:
            set_agency_config(key, value)
