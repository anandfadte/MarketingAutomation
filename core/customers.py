"""Multi-tenant customer, integration settings (Fernet-encrypted at rest), and run-history service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select

from core.crypto import decrypt_secret, encrypt_secret
from db.database import get_db
from db.models import Customer, CustomerIntegration, RunHistoryRecord

SECRET_FIELDS = {
    "google_client_secret",
    "google_refresh_token",
    "pagespeed_api_key",
    "semrush_api_key",
    "ahrefs_api_key",
    "wordpress_app_password",
    "gbp_refresh_token",
    "trustpilot_api_key",
    "trustpilot_api_secret",
    "geo_provider_api_key",
    "hubspot_api_key",
}

FLAG_FIELDS = {
    "seo_live",
    "google_ads_live",
    "meta_ads_live",
    "content_live",
    "seo_provider_enabled",
    "wordpress_enabled",
    "geo_live",
}

NON_SECRET_FIELDS = {
    "gsc_site_url",
    "ga4_property_id",
    "google_client_id",
    "seo_provider",
    "seo_competitor_domains",
    "wordpress_base_url",
    "wordpress_username",
    "gbp_account_id",
    "gbp_location_id",
    "trustpilot_business_unit_id",
    "google_ads_customer_id",
    "meta_ad_account_id",
    "target_cpa",
    "target_roas",
    "paused_channels",
}


def _customer_to_dict(c: Customer) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "website_url": c.website_url,
        "industry": c.industry,
        "status": c.status,
        "contact_email": c.contact_email,
        "contact_name": c.contact_name,
        "alert_health_min": c.alert_health_min,
        "alert_reputation_min": c.alert_reputation_min,
        "alert_seo_drop": c.alert_seo_drop,
        "alert_pending_max": c.alert_pending_max,
        "portal_can_approve": bool(c.portal_can_approve),
        "report_schedule": c.report_schedule or "off",
        "last_report_sent_at": c.last_report_sent_at.isoformat() if c.last_report_sent_at else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def list_customers() -> list[dict[str, Any]]:
    """Return all onboarded customers ordered by ID."""
    with get_db() as db:
        rows = db.scalars(select(Customer).order_by(Customer.id.asc())).all()
        return [_customer_to_dict(r) for r in rows]


def get_customer(customer_id: int) -> dict[str, Any] | None:
    """Fetch a single customer by integer ID."""
    with get_db() as db:
        c = db.get(Customer, customer_id)
        return _customer_to_dict(c) if c else None


def create_customer(*, name: str, website_url: str, industry: str | None = None, contact_email: str | None = None, contact_name: str | None = None) -> dict[str, Any]:
    """Onboard a new customer with every integration unconfigured and every feature flag OFF."""
    with get_db() as db:
        customer = Customer(
            name=name.strip(),
            website_url=website_url.strip(),
            industry=industry.strip() if industry else None,
            status="active",
            contact_email=contact_email.strip() if contact_email else None,
            contact_name=contact_name.strip() if contact_name else None,
        )
        db.add(customer)
        db.flush()

        integ = CustomerIntegration(
            customer_id=customer.id,
            seo_live=False,
            google_ads_live=False,
            meta_ads_live=False,
            content_live=False,
            seo_provider_enabled=False,
            wordpress_enabled=False,
            geo_live=False,
            paused_channels=[],
            gsc_site_url="",
            ga4_property_id="",
            google_client_id="",
            google_client_secret="",
            google_refresh_token="",
            pagespeed_api_key="",
            seo_provider="semrush",
            semrush_api_key="",
            ahrefs_api_key="",
            seo_competitor_domains="",
            wordpress_base_url="",
            wordpress_username="",
            wordpress_app_password="",
            gbp_account_id="",
            gbp_location_id="",
            gbp_refresh_token="",
            trustpilot_api_key="",
            trustpilot_api_secret="",
            trustpilot_business_unit_id="",
            geo_provider_api_key="",
            google_ads_customer_id="",
            meta_ad_account_id="",
        )
        db.add(integ)
        db.flush()
        return _customer_to_dict(customer)


_UNSET = object()


def update_customer(
    customer_id: int,
    *,
    name: str | None = None,
    website_url: str | None = None,
    industry: str | None = None,
    status: str | None = None,
    contact_email: str | None = None,
    contact_name: str | None = None,
    alert_health_min=_UNSET,
    alert_reputation_min=_UNSET,
    alert_seo_drop=_UNSET,
    alert_pending_max=_UNSET,
    portal_can_approve=_UNSET,
    report_schedule=_UNSET,
) -> dict[str, Any]:
    """Update top-level customer fields (name, website_url, industry, status, contact, alerts)."""
    with get_db() as db:
        c = db.get(Customer, customer_id)
        if c is None:
            raise KeyError(f"Customer {customer_id} not found.")
        if name is not None:
            c.name = name.strip()
        if website_url is not None:
            c.website_url = website_url.strip()
        if industry is not None:
            c.industry = industry.strip() or None
        if status is not None:
            if status not in {"active", "paused"}:
                raise ValueError("Customer status must be 'active' or 'paused'.")
            c.status = status
        if contact_email is not None:
            c.contact_email = contact_email.strip() or None
        if contact_name is not None:
            c.contact_name = contact_name.strip() or None
        if alert_health_min is not _UNSET:
            c.alert_health_min = int(alert_health_min) if alert_health_min not in (None, "") else None
        if alert_reputation_min is not _UNSET:
            c.alert_reputation_min = float(alert_reputation_min) if alert_reputation_min not in (None, "") else None
        if alert_seo_drop is not _UNSET:
            c.alert_seo_drop = int(alert_seo_drop) if alert_seo_drop not in (None, "") else None
        if alert_pending_max is not _UNSET:
            c.alert_pending_max = int(alert_pending_max) if alert_pending_max not in (None, "") else None
        if portal_can_approve is not _UNSET:
            c.portal_can_approve = bool(portal_can_approve)
        if report_schedule is not _UNSET:
            if report_schedule not in {"off", "weekly", "monthly"}:
                raise ValueError("report_schedule must be 'off', 'weekly' or 'monthly'.")
            c.report_schedule = report_schedule
        c.updated_at = datetime.now(timezone.utc)
        db.flush()
        return _customer_to_dict(c)


def _ensure_integration_row(db, customer_id: int) -> CustomerIntegration:
    c = db.get(Customer, customer_id)
    if c is None:
        raise KeyError(f"Customer {customer_id} not found.")
    integ = db.scalars(
        select(CustomerIntegration).where(CustomerIntegration.customer_id == customer_id)
    ).first()
    if integ is None:
        integ = CustomerIntegration(customer_id=customer_id)
        db.add(integ)
        db.flush()
    return integ


def get_customer_integrations(customer_id: int) -> dict[str, Any]:
    """Return customer integration settings & feature flags without ever decrypting secrets."""
    with get_db() as db:
        c = db.get(Customer, customer_id)
        if c is None:
            raise KeyError(f"Customer {customer_id} not found.")
        integ = _ensure_integration_row(db, customer_id)

        flags = {k: bool(getattr(integ, k)) for k in FLAG_FIELDS}
        data: dict[str, Any] = {
            "customer_id": customer_id,
            "customer_name": c.name,
            "website_url": c.website_url,
            "industry": c.industry,
            "status": c.status,
            "contact_email": c.contact_email,
            "contact_name": c.contact_name,
            "alert_health_min": c.alert_health_min,
            "alert_reputation_min": c.alert_reputation_min,
            "alert_seo_drop": c.alert_seo_drop,
            "alert_pending_max": c.alert_pending_max,
            "portal_enabled": bool(c.portal_enabled),
            "portal_username": c.portal_username,
            "portal_can_approve": bool(c.portal_can_approve),
            "report_schedule": c.report_schedule or "off",
            "last_report_sent_at": c.last_report_sent_at.isoformat() if c.last_report_sent_at else None,
            "phase_flags": flags,
            **flags,
        }
        for k in NON_SECRET_FIELDS:
            val = getattr(integ, k)
            data[k] = val if val is not None else ("" if k not in {"target_cpa", "target_roas", "paused_channels"} else val)

        for k in SECRET_FIELDS:
            raw_val = getattr(integ, k) or ""
            configured = bool(raw_val)
            data[f"{k}_configured"] = configured
            data[k] = "••••configured" if configured else ""

        data["updated_at"] = integ.updated_at.isoformat() if integ.updated_at else None
        return data


def update_customer_integrations(customer_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Save customer-scoped credentials (Fernet-encrypted at rest) and feature flags."""
    with get_db() as db:
        c = db.get(Customer, customer_id)
        if c is None:
            raise KeyError(f"Customer {customer_id} not found.")
        integ = _ensure_integration_row(db, customer_id)

        if "name" in updates and updates["name"] is not None:
            c.name = str(updates["name"]).strip()
        if "website_url" in updates and updates["website_url"] is not None:
            c.website_url = str(updates["website_url"]).strip()
        if "industry" in updates:
            c.industry = (str(updates["industry"]).strip() or None) if updates["industry"] is not None else None
        if "status" in updates and updates["status"] in {"active", "paused"}:
            c.status = updates["status"]

        for k in FLAG_FIELDS:
            if k in updates and updates[k] is not None:
                setattr(integ, k, bool(updates[k]))

        for k in NON_SECRET_FIELDS:
            if k in updates:
                setattr(integ, k, updates[k])

        for k in SECRET_FIELDS:
            if k in updates and updates[k] is not None:
                new_val = str(updates[k]).strip()
                if new_val.startswith("••••"):
                    continue
                setattr(integ, k, encrypt_secret(new_val))

        integ.updated_at = datetime.now(timezone.utc)
        c.updated_at = datetime.now(timezone.utc)
        db.flush()

    return get_customer_integrations(customer_id)


def clear_customer_secret(customer_id: int, field_name: str) -> dict[str, Any]:
    """Explicitly clear one secret credential field for a customer."""
    if field_name not in SECRET_FIELDS:
        raise ValueError(f"Unknown secret field '{field_name}'.")
    with get_db() as db:
        integ = _ensure_integration_row(db, customer_id)
        setattr(integ, field_name, "")
        integ.updated_at = datetime.now(timezone.utc)
    return get_customer_integrations(customer_id)


def build_customer_connectors(customer_id: int) -> dict[str, Any]:
    """Instantiate connectors strictly from this customer's stored credentials.

    This is the ONLY place in the codebase where encrypted SECRET_FIELDS are decrypted.
    """
    from connectors.geo_visibility import GeoVisibilityConnector
    from connectors.google_ads_mock import GoogleAdsMockConnector
    from connectors.google_business_profile import GoogleBusinessProfileConnector
    from connectors.gsc_ga4 import GSCGA4Connector
    from connectors.hubspot import HubSpotConnector
    from connectors.meta_marketing_mock import MetaMarketingMockConnector
    from connectors.pagespeed import PageSpeedConnector
    from connectors.seo_data_provider import SEODataProviderConnector
    from connectors.telegram import TelegramApprovalConnector
    from connectors.trustpilot import TrustpilotConnector
    from connectors.wordpress_cms import WordPressCMSConnector

    with get_db() as db:
        c = db.get(Customer, customer_id)
        if c is None:
            raise KeyError(f"Customer {customer_id} not found.")
        integ = _ensure_integration_row(db, customer_id)

        website_url = c.website_url or ""
        gsc_site_url = integ.gsc_site_url or website_url
        ga4_property_id = integ.ga4_property_id or ""
        google_client_id = integ.google_client_id or ""
        google_client_secret = decrypt_secret(integ.google_client_secret)
        google_refresh_token = decrypt_secret(integ.google_refresh_token)
        pagespeed_api_key = decrypt_secret(integ.pagespeed_api_key)
        seo_provider_enabled = bool(integ.seo_provider_enabled)
        seo_provider = integ.seo_provider or "semrush"
        semrush_api_key = decrypt_secret(integ.semrush_api_key)
        ahrefs_api_key = decrypt_secret(integ.ahrefs_api_key)
        seo_competitor_domains = integ.seo_competitor_domains or ""
        wordpress_enabled = bool(integ.wordpress_enabled)
        wordpress_base_url = integ.wordpress_base_url or ""
        wordpress_username = integ.wordpress_username or ""
        wordpress_app_password = decrypt_secret(integ.wordpress_app_password)
        gbp_account_id = integ.gbp_account_id or ""
        gbp_location_id = integ.gbp_location_id or ""
        gbp_refresh_token = decrypt_secret(integ.gbp_refresh_token) or google_refresh_token
        trustpilot_api_key = decrypt_secret(integ.trustpilot_api_key)
        trustpilot_api_secret = decrypt_secret(integ.trustpilot_api_secret)
        trustpilot_business_unit_id = integ.trustpilot_business_unit_id or ""
        hubspot_api_key = decrypt_secret(integ.hubspot_api_key)

        safe_config = {
            "customer_id": customer_id,
            "customer_name": c.name,
            "website_url": website_url,
            "gsc_site_url": gsc_site_url,
            "ga4_property_id": ga4_property_id,
            "seo_competitor_domains": seo_competitor_domains,
            "gbp_location_id": gbp_location_id,
            "trustpilot_business_unit_id": trustpilot_business_unit_id,
            "google_ads_customer_id": integ.google_ads_customer_id or "",
            "meta_ad_account_id": integ.meta_ad_account_id or "",
            "target_cpa": integ.target_cpa,
            "target_roas": integ.target_roas,
        }

    return {
        "config": safe_config,
        "telegram": TelegramApprovalConnector(),
        "gsc_ga4": GSCGA4Connector(
            client_id=google_client_id,
            client_secret=google_client_secret,
            refresh_token=google_refresh_token,
            site_url=gsc_site_url,
            ga4_property_id=ga4_property_id,
        ),
        "pagespeed": PageSpeedConnector(api_key=pagespeed_api_key),
        "seo_provider": SEODataProviderConnector(
            enabled=seo_provider_enabled,
            provider=seo_provider,
            semrush_api_key=semrush_api_key,
            ahrefs_api_key=ahrefs_api_key,
        ),
        "wordpress": WordPressCMSConnector(
            enabled=wordpress_enabled,
            base_url=wordpress_base_url,
            username=wordpress_username,
            app_password=wordpress_app_password,
        ),
        "gbp": GoogleBusinessProfileConnector(
            client_id=google_client_id,
            client_secret=google_client_secret,
            refresh_token=gbp_refresh_token,
            account_id=gbp_account_id,
            location_id=gbp_location_id,
        ),
        "trustpilot": TrustpilotConnector(
            api_key=trustpilot_api_key,
            api_secret=trustpilot_api_secret,
            business_unit_id=trustpilot_business_unit_id,
        ),
        "hubspot": HubSpotConnector(api_key=hubspot_api_key),
        "geo": GeoVisibilityConnector(),
        "google_ads_mock": GoogleAdsMockConnector(),
        "meta_marketing_mock": MetaMarketingMockConnector(),
    }


def get_customer_connector_health(customer_id: int) -> list[dict[str, Any]]:
    """Return health checks for all connectors scoped strictly to `customer_id`."""
    bundle = build_customer_connectors(customer_id)
    ordered = [
        bundle["telegram"],
        bundle["gsc_ga4"],
        bundle["pagespeed"],
        bundle["seo_provider"],
        bundle["wordpress"],
        bundle["gbp"],
        bundle["trustpilot"],
        bundle["geo"],
        bundle["google_ads_mock"],
        bundle["meta_marketing_mock"],
    ]
    return [c.health_check().__dict__ for c in ordered]


def record_run_history(
    *,
    run_id: str,
    customer_id: int,
    thread_id: str,
    agent_name: str,
    task_type: str,
    status: str,
    digest_markdown: str = "",
    insights: list[dict[str, Any]] | None = None,
    errors: list[str] | None = None,
    mock: bool = False,
    proposal_count: int = 0,
    scheduled: bool = False,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist a customer-scoped run-history entry."""
    now = datetime.now(timezone.utc)
    rec = RunHistoryRecord(
        id=run_id,
        customer_id=customer_id,
        thread_id=thread_id,
        agent_name=agent_name,
        task_type=task_type,
        status=status,
        digest_markdown=digest_markdown,
        insights=insights or [],
        errors=errors or [],
        mock=mock,
        proposal_count=proposal_count,
        scheduled=scheduled,
        started_at=started_at or now,
        completed_at=now,
    )
    with get_db() as db:
        db.add(rec)
        db.flush()
        return _run_to_dict(rec)


def list_run_history(*, customer_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """List run history entries for one customer, newest first."""
    with get_db() as db:
        stmt = (
            select(RunHistoryRecord)
            .where(RunHistoryRecord.customer_id == customer_id)
            .order_by(desc(RunHistoryRecord.started_at))
            .limit(limit)
        )
        rows = db.scalars(stmt).all()
        return [_run_to_dict(r) for r in rows]


def get_latest_run(customer_id: int, *, agent_name: str | None = None) -> dict[str, Any] | None:
    """Fetch the most recent run for a customer (optionally filtered by agent)."""
    with get_db() as db:
        stmt = select(RunHistoryRecord).where(RunHistoryRecord.customer_id == customer_id)
        if agent_name:
            stmt = stmt.where(RunHistoryRecord.agent_name == agent_name)
        stmt = stmt.order_by(desc(RunHistoryRecord.started_at)).limit(1)
        row = db.scalars(stmt).first()
        return _run_to_dict(row) if row else None


def _run_to_dict(r: RunHistoryRecord) -> dict[str, Any]:
    return {
        "id": r.id,
        "customer_id": r.customer_id,
        "thread_id": r.thread_id,
        "agent_name": r.agent_name,
        "task_type": r.task_type,
        "status": r.status,
        "digest_markdown": r.digest_markdown,
        "insights": r.insights or [],
        "errors": r.errors or [],
        "mock": r.mock,
        "proposal_count": r.proposal_count,
        "scheduled": r.scheduled,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
    }
