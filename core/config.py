"""Configuration management and phase feature flags for Marketing Automation Leap."""

from functools import lru_cache
from typing import Literal
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # App & Database
    app_name: str = "Marketing Automation Leap"
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/marketing_automation"

    # Security: Credential Encryption (F026) & Agency Authentication (F027)
    credentials_encryption_key: str = ""
    auth_enabled: bool = True
    auth_secret_key: str = ""
    auth_session_ttl_hours: int = 24
    agency_username: str = "admin"
    agency_password_hash: str = ""
    agency_password: str = ""

    # Phase Feature Flags (live vs. mock-only)
    seo_live: bool = True
    google_ads_live: bool = False
    meta_ads_live: bool = False
    content_live: bool = False

    # Sub-feature Flags
    seo_provider_enabled: bool = False
    seo_provider: Literal["semrush", "ahrefs"] = "semrush"
    wordpress_enabled: bool = False
    geo_live: bool = False

    # LLM Provider
    llm_provider: Literal["openai", "anthropic", "gemini", "none"] = "openai"
    llm_model: str = ""  # blank = the provider's current default (core/llm.py)
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    google_api_key: str = ""

    # Telegram Approval Channel
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_webhook_url: str = ""
    telegram_webhook_secret: str = ""
    telegram_use_polling: bool = False

    # Google Search Console & GA4
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    gsc_site_url: str = ""
    ga4_property_id: str = ""

    # Google PageSpeed Insights
    pagespeed_api_key: str = ""

    # Semrush / Ahrefs
    semrush_api_key: str = ""
    ahrefs_api_key: str = ""
    seo_competitor_domains: str = ""

    # WordPress CMS
    wordpress_base_url: str = ""
    wordpress_username: str = ""
    wordpress_app_password: str = ""

    # Google Business Profile
    gbp_account_id: str = ""
    gbp_location_id: str = ""
    gbp_refresh_token: str = ""

    # Trustpilot
    trustpilot_api_key: str = ""
    trustpilot_api_secret: str = ""
    trustpilot_business_unit_id: str = ""

    # GEO Visibility
    geo_provider_api_key: str = ""

    # Scheduler
    weekly_digest_cron: str = "0 9 * * 1"
    tech_health_cron: str = "0 6 * * *"
    agent_cron: str = "30 1 * * *"  # account manager agent, UTC (07:00 India time)

    # Optional Email (SMTP) for sending client weekly reports (F036)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""

    # Guardrails / Default Client Policy
    default_client_id: str = "default-client"
    auto_approve_enabled: bool = False

    @property
    def competitor_domain_list(self) -> list[str]:
        if not self.seo_competitor_domains:
            return []
        return [d.strip() for d in self.seo_competitor_domains.split(",") if d.strip()]

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgres")

    def phase_flags(self) -> dict[str, bool]:
        """Return feature flag status for all phases."""
        return {
            "SEO_LIVE": self.seo_live,
            "GOOGLE_ADS_LIVE": self.google_ads_live,
            "META_ADS_LIVE": self.meta_ads_live,
            "CONTENT_LIVE": self.content_live,
            "SEO_PROVIDER_ENABLED": self.seo_provider_enabled,
            "WORDPRESS_ENABLED": self.wordpress_enabled,
            "GEO_LIVE": self.geo_live,
        }


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
