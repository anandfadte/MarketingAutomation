"""Database engine, session management, and LangGraph checkpointer setup."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from core.config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """SQLAlchemy declarative base for all ORM models."""


_engine = None
_SessionLocal = None
_checkpointer = None


def _build_engine(database_url: str):
    connect_args = {}
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
    return create_engine(
        database_url,
        pool_pre_ping=True,
        future=True,
        connect_args=connect_args,
    )


def get_engine():
    """Return (and lazily initialize) the SQLAlchemy engine."""
    global _engine, _SessionLocal
    if _engine is None:
        settings = get_settings()
        _engine = _build_engine(settings.database_url)
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return _engine


def reset_engine(database_url: str | None = None) -> None:
    """Reinitialize engine/sessionmaker (primarily for tests)."""
    global _engine, _SessionLocal, _checkpointer
    if _engine is not None:
        _engine.dispose()
    url = database_url or get_settings().database_url
    _engine = _build_engine(url)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    _checkpointer = MemorySaver()


def get_session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


@contextmanager
def get_db() -> Iterator[Session]:
    """Provide a transactional SQLAlchemy session."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _add_missing_columns(conn, insp) -> None:
    """ALTER TABLE ADD COLUMN for model columns absent from an older database (create_all never alters)."""
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing or col.primary_key:
                continue
            ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(conn.dialect)}'
            default = col.default.arg if col.default is not None and col.default.is_scalar else None
            if isinstance(default, bool):
                is_pg = conn.dialect.name == "postgresql"
                ddl += " DEFAULT " + (("TRUE" if default else "FALSE") if is_pg else str(int(default)))
            elif isinstance(default, (int, float)):
                ddl += f" DEFAULT {default}"
            elif isinstance(default, str):
                ddl += " DEFAULT '" + default.replace("'", "''") + "'"
            conn.execute(text(ddl))
            logger.info("Added missing column %s.%s", table.name, col.name)


def init_db() -> None:
    """Create tables if missing, backfill customer_id columns on legacy local DBs, and ensure customer_id=1 exists."""
    import db.models  # noqa: F401
    from db.models import Customer, CustomerIntegration

    engine = get_engine()
    Base.metadata.create_all(bind=engine)

    # Safe runtime backfill if an existing SQLite DB was created before 0002_multi_tenant_customers
    with engine.begin() as conn:
        from sqlalchemy import inspect

        insp = inspect(conn)
        for tbl in ("client_workspaces", "proposals", "audit_logs", "metric_snapshots"):
            if insp.has_table(tbl):
                cols = {c["name"] for c in insp.get_columns(tbl)}
                if "customer_id" not in cols:
                    conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN customer_id INTEGER NOT NULL DEFAULT 1"))

        _add_missing_columns(conn, insp)

    settings = get_settings()
    with get_db() as db:
        first = db.get(Customer, 1)
        if first is None:
            site = settings.gsc_site_url or "https://example.com/"
            name = "Example.com (Demo Site)"
            if settings.gsc_site_url:
                from urllib.parse import urlparse

                host = urlparse(settings.gsc_site_url).netloc or settings.gsc_site_url
                name = host.lstrip("www.") or name
            first = Customer(
                id=1,
                name=name,
                website_url=site,
                industry="SaaS / Agency Demo",
                status="active",
            )
            db.add(first)
            db.flush()

        integ = db.query(CustomerIntegration).filter(CustomerIntegration.customer_id == 1).first()
        if integ is None:
            from core.crypto import encrypt_secret

            integ = CustomerIntegration(
                customer_id=1,
                seo_live=settings.seo_live,
                google_ads_live=settings.google_ads_live,
                meta_ads_live=settings.meta_ads_live,
                content_live=settings.content_live,
                seo_provider_enabled=settings.seo_provider_enabled,
                wordpress_enabled=settings.wordpress_enabled,
                geo_live=settings.geo_live,
                gsc_site_url=settings.gsc_site_url,
                ga4_property_id=settings.ga4_property_id,
                google_client_id=settings.google_client_id,
                google_client_secret=encrypt_secret(settings.google_client_secret),
                google_refresh_token=encrypt_secret(settings.google_refresh_token),
                pagespeed_api_key=encrypt_secret(settings.pagespeed_api_key),
                seo_provider=settings.seo_provider,
                semrush_api_key=encrypt_secret(settings.semrush_api_key),
                ahrefs_api_key=encrypt_secret(settings.ahrefs_api_key),
                seo_competitor_domains=settings.seo_competitor_domains,
                wordpress_base_url=settings.wordpress_base_url,
                wordpress_username=settings.wordpress_username,
                wordpress_app_password=encrypt_secret(settings.wordpress_app_password),
                gbp_account_id=settings.gbp_account_id,
                gbp_location_id=settings.gbp_location_id,
                gbp_refresh_token=encrypt_secret(settings.gbp_refresh_token),
                trustpilot_api_key=encrypt_secret(settings.trustpilot_api_key),
                trustpilot_api_secret=encrypt_secret(settings.trustpilot_api_secret),
                trustpilot_business_unit_id=settings.trustpilot_business_unit_id,
                geo_provider_api_key=encrypt_secret(settings.geo_provider_api_key),
            )
            db.add(integ)
            db.flush()

        # Encrypt any legacy plaintext secret fields across all customer rows (F026)
        from core.crypto import encrypt_secret, is_encrypted
        from core.customers import SECRET_FIELDS

        for row in db.query(CustomerIntegration).all():
            for field in SECRET_FIELDS:
                val = getattr(row, field)
                if val and not is_encrypted(val):
                    setattr(row, field, encrypt_secret(val))


def check_db_health() -> bool:
    """Verify database connectivity."""
    try:
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("Database health check failed: %s", exc)
        return False


def get_checkpointer():
    """Return the LangGraph checkpointer (PostgresSaver if Postgres is reachable, else MemorySaver)."""
    global _checkpointer
    if _checkpointer is not None:
        return _checkpointer

    settings = get_settings()
    if settings.is_postgres:
        try:
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg_pool import ConnectionPool

            pg_url = settings.database_url.replace("postgresql+psycopg://", "postgresql://")
            pool = ConnectionPool(conninfo=pg_url, max_size=10, kwargs={"autocommit": True})
            saver = PostgresSaver(pool)
            saver.setup()
            _checkpointer = saver
            logger.info("Initialized LangGraph PostgresSaver checkpointer.")
            return _checkpointer
        except Exception as exc:
            logger.warning(
                "PostgresSaver unavailable (%s); falling back to MemorySaver for LangGraph checkpoints.",
                exc,
            )

    _checkpointer = MemorySaver()
    return _checkpointer
