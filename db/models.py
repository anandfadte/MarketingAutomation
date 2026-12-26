"""SQLAlchemy ORM models for multi-tenant customers, integrations, proposals, run history, audit log, and snapshots."""

from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import uuid4

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Customer(Base):
    """Top-level agency customer / tenant entity."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    website_url: Mapped[str] = mapped_column(String(512), default="")
    industry: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)  # active | paused
    contact_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Alert thresholds (None = disabled)
    alert_health_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alert_reputation_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    alert_seo_drop: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alert_pending_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_alert_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Client portal access
    portal_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    portal_username: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    portal_password_hash: Mapped[str | None] = mapped_column(String(512), nullable=True)
    portal_can_approve: Mapped[bool] = mapped_column(Boolean, default=False)
    # Scheduled client report emails: off | weekly | monthly
    report_schedule: Mapped[str] = mapped_column(String(16), default="off")
    last_report_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class CustomerIntegration(Base):
    """Per-customer isolated credentials, integration settings, and feature flags."""

    __tablename__ = "customer_integrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )

    # Feature flags (all False by default on newly onboarded customers)
    seo_live: Mapped[bool] = mapped_column(Boolean, default=False)
    google_ads_live: Mapped[bool] = mapped_column(Boolean, default=False)
    meta_ads_live: Mapped[bool] = mapped_column(Boolean, default=False)
    content_live: Mapped[bool] = mapped_column(Boolean, default=False)
    seo_provider_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    wordpress_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    geo_live: Mapped[bool] = mapped_column(Boolean, default=False)
    paused_channels: Mapped[list] = mapped_column(JSON, default=list)

    # Google Search Console & GA4
    gsc_site_url: Mapped[str] = mapped_column(String(512), default="")
    ga4_property_id: Mapped[str] = mapped_column(String(128), default="")
    google_client_id: Mapped[str] = mapped_column(String(512), default="")
    google_client_secret: Mapped[str] = mapped_column(String(512), default="")
    google_refresh_token: Mapped[str] = mapped_column(Text, default="")

    # PageSpeed Insights
    pagespeed_api_key: Mapped[str] = mapped_column(String(512), default="")

    # Semrush / Ahrefs
    seo_provider: Mapped[str] = mapped_column(String(32), default="semrush")
    semrush_api_key: Mapped[str] = mapped_column(String(512), default="")
    ahrefs_api_key: Mapped[str] = mapped_column(String(512), default="")
    seo_competitor_domains: Mapped[str] = mapped_column(Text, default="")

    # WordPress CMS
    wordpress_base_url: Mapped[str] = mapped_column(String(512), default="")
    wordpress_username: Mapped[str] = mapped_column(String(255), default="")
    wordpress_app_password: Mapped[str] = mapped_column(String(512), default="")

    # Google Business Profile
    gbp_account_id: Mapped[str] = mapped_column(String(255), default="")
    gbp_location_id: Mapped[str] = mapped_column(String(255), default="")
    gbp_refresh_token: Mapped[str] = mapped_column(Text, default="")

    # Trustpilot
    trustpilot_api_key: Mapped[str] = mapped_column(String(512), default="")
    trustpilot_api_secret: Mapped[str] = mapped_column(String(512), default="")
    trustpilot_business_unit_id: Mapped[str] = mapped_column(String(255), default="")

    # GEO & Paid Ads IDs / Targets
    geo_provider_api_key: Mapped[str] = mapped_column(String(512), default="")
    google_ads_customer_id: Mapped[str] = mapped_column(String(128), default="")
    meta_ad_account_id: Mapped[str] = mapped_column(String(128), default="")
    target_cpa: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_roas: Mapped[float | None] = mapped_column(Float, nullable=True)

    # HubSpot CRM
    hubspot_api_key: Mapped[str] = mapped_column(String(512), default="")

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class RunHistoryRecord(Base):
    """Per-customer agent execution history (including digest output & schedule tracking)."""

    __tablename__ = "run_history"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    thread_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    agent_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    task_type: Mapped[str] = mapped_column(String(128), default="full_run")
    status: Mapped[str] = mapped_column(String(32), default="completed", index=True)
    digest_markdown: Mapped[str] = mapped_column(Text, default="")
    insights: Mapped[list] = mapped_column(JSON, default=list)
    errors: Mapped[list] = mapped_column(JSON, default=list)
    mock: Mapped[bool] = mapped_column(Boolean, default=False)
    proposal_count: Mapped[int] = mapped_column(Integer, default=0)
    scheduled: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ClientWorkspace(Base):
    """Legacy/compatibility workspace record linked to Customer."""

    __tablename__ = "client_workspaces"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False, default=1
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    site_url: Mapped[str] = mapped_column(String(512), default="")
    ga4_property_id: Mapped[str] = mapped_column(String(128), default="")
    gbp_location_id: Mapped[str] = mapped_column(String(255), default="")
    trustpilot_business_unit_id: Mapped[str] = mapped_column(String(255), default="")
    target_cpa: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_roas: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    paused_channels: Mapped[list] = mapped_column(JSON, default=list)
    playbook_config: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class ProposalRecord(Base):
    """Persisted approval-gated proposal scoped to a customer."""

    __tablename__ = "proposals"

    proposal_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False, default=1
    )
    thread_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    client_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False, default="default-client")
    agent_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    action_type: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    before_state: Mapped[dict] = mapped_column(JSON, default=dict)
    after_state: Mapped[dict] = mapped_column(JSON, default=dict)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    impact_estimate: Mapped[str] = mapped_column(String(512), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.8)
    mock: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decision_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    execution_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class AuditLogRecord(Base):
    """Immutable audit log of every agent run, proposal, approval, execution, and outcome delta."""

    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False, default=1
    )
    event_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    client_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False, default="default-client")
    agent_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    proposal_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    thread_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    actor: Mapped[str] = mapped_column(String(128), default="system")
    summary: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    before_metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    mock: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class MetricSnapshot(Base):
    """Time-series metric snapshots scoped per customer for week-over-week & CWV comparisons."""

    __tablename__ = "metric_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False, default=1
    )
    client_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source: Mapped[str] = mapped_column(String(64), index=True, nullable=False)  # gsc_query | pagespeed | ga4 | geo
    dimension_key: Mapped[str] = mapped_column(String(512), index=True, nullable=False)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class AgencyConfig(Base):
    """Agency-wide configuration stored in DB (overrides .env values). Secrets are Fernet-encrypted."""

    __tablename__ = "agency_config"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    label: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class CustomerMetricsSnapshot(Base):
    """Daily snapshot of key KPIs per customer for delta calculations on the dashboard."""

    __tablename__ = "customer_metrics_snapshots"
    __table_args__ = (UniqueConstraint("customer_id", "snapshot_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    seo_authority: Mapped[float | None] = mapped_column(Float, nullable=True)
    reputation_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    organic_keywords: Mapped[int | None] = mapped_column(Integer, nullable=True)
    organic_traffic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    review_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hubspot_open_deals: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ReviewReplyProposal(Base):
    """Tracks AI-drafted review replies awaiting Telegram approval before posting."""

    __tablename__ = "review_reply_proposals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)  # trustpilot | google
    review_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    review_author: Mapped[str] = mapped_column(String(255), default="")
    review_rating: Mapped[int] = mapped_column(Integer, default=0)
    review_text: Mapped[str] = mapped_column(Text, default="")
    draft_reply: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)  # pending | approved | rejected | posted | failed
    telegram_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SiteAudit(Base):
    """One instant website audit, for a prospect or an existing client."""

    __tablename__ = "site_audits"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    score: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class BrandProfile(Base):
    """Per-client brand rules that AI drafts are checked against."""

    __tablename__ = "brand_profiles"

    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), primary_key=True)
    tone: Mapped[str] = mapped_column(Text, default="")
    audience: Mapped[str] = mapped_column(Text, default="")
    brand_names: Mapped[list] = mapped_column(JSON, default=list)
    competitor_names: Mapped[list] = mapped_column(JSON, default=list)
    banned_phrases: Mapped[list] = mapped_column(JSON, default=list)
    caution_phrases: Mapped[list] = mapped_column(JSON, default=list)
    block_risky_claims: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class VisibilityPrompt(Base):
    """A buyer question tracked across AI engines for one client."""

    __tablename__ = "visibility_prompts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False)
    text: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class VisibilityAnswer(Base):
    """One AI answer, kept as evidence, with what it said about the brand."""

    __tablename__ = "visibility_answers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False)
    prompt_text: Mapped[str] = mapped_column(String(500), nullable=False)
    engine: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(16), default="api")  # api | pasted
    answer: Mapped[str] = mapped_column(Text, default="")
    mentioned: Mapped[bool] = mapped_column(Boolean, default=False)
    cited: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    competitors: Mapped[list] = mapped_column(JSON, default=list)
    web_search: Mapped[bool] = mapped_column(Boolean, default=False)  # the engine searched the web
    sources: Mapped[list] = mapped_column(JSON, default=list)  # pages the engine cited
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class AdsReport(Base):
    """What one uploaded export, or one pull from the platform, showed. The raw rows are not kept."""

    __tablename__ = "ads_reports"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(16))  # google | meta
    kind: Mapped[str] = mapped_column(String(24))  # search_terms | campaigns | ad_sets | ads
    filename: Mapped[str] = mapped_column(String(200), default="")
    currency: Mapped[str] = mapped_column(String(8), default="")
    period: Mapped[str] = mapped_column(String(80), default="")
    is_sample: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(16), default="upload")  # upload | api
    totals: Mapped[dict] = mapped_column(JSON, default=dict)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    negatives: Mapped[list] = mapped_column(JSON, default=list)
    winners: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


class AgentRun(Base):
    """One pass of the account manager agent over one client: what it did and what it found."""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True, nullable=False)
    batch_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # schedule | manual
    status: Mapped[str] = mapped_column(String(16), default="completed")  # completed | failed | skipped
    steps: Mapped[list] = mapped_column(JSON, default=list)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    drafted: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    ai_used: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_note: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
