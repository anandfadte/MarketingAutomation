"""Multi-tenant customer entities, integration config, run history, and customer_id FKs.

Revision ID: 0002_multi_tenant_customers
Revises: 0001_initial
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_multi_tenant_customers"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("website_url", sa.String(length=512), nullable=True),
        sa.Column("industry", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active", index=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "customer_integrations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, unique=True, index=True),
        sa.Column("seo_live", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("google_ads_live", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("meta_ads_live", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("content_live", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("seo_provider_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("wordpress_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("geo_live", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("paused_channels", sa.JSON(), nullable=True),
        sa.Column("gsc_site_url", sa.String(length=512), nullable=True),
        sa.Column("ga4_property_id", sa.String(length=128), nullable=True),
        sa.Column("google_client_id", sa.String(length=512), nullable=True),
        sa.Column("google_client_secret", sa.String(length=512), nullable=True),
        sa.Column("google_refresh_token", sa.Text(), nullable=True),
        sa.Column("pagespeed_api_key", sa.String(length=512), nullable=True),
        sa.Column("seo_provider", sa.String(length=32), nullable=True),
        sa.Column("semrush_api_key", sa.String(length=512), nullable=True),
        sa.Column("ahrefs_api_key", sa.String(length=512), nullable=True),
        sa.Column("seo_competitor_domains", sa.Text(), nullable=True),
        sa.Column("wordpress_base_url", sa.String(length=512), nullable=True),
        sa.Column("wordpress_username", sa.String(length=255), nullable=True),
        sa.Column("wordpress_app_password", sa.String(length=512), nullable=True),
        sa.Column("gbp_account_id", sa.String(length=255), nullable=True),
        sa.Column("gbp_location_id", sa.String(length=255), nullable=True),
        sa.Column("gbp_refresh_token", sa.Text(), nullable=True),
        sa.Column("trustpilot_api_key", sa.String(length=512), nullable=True),
        sa.Column("trustpilot_api_secret", sa.String(length=512), nullable=True),
        sa.Column("trustpilot_business_unit_id", sa.String(length=255), nullable=True),
        sa.Column("geo_provider_api_key", sa.String(length=512), nullable=True),
        sa.Column("google_ads_customer_id", sa.String(length=128), nullable=True),
        sa.Column("meta_ad_account_id", sa.String(length=128), nullable=True),
        sa.Column("target_cpa", sa.Float(), nullable=True),
        sa.Column("target_roas", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "run_history",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("thread_id", sa.String(length=128), nullable=False, index=True),
        sa.Column("agent_name", sa.String(length=128), nullable=False, index=True),
        sa.Column("task_type", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, index=True),
        sa.Column("digest_markdown", sa.Text(), nullable=True),
        sa.Column("insights", sa.JSON(), nullable=True),
        sa.Column("errors", sa.JSON(), nullable=True),
        sa.Column("mock", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("proposal_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("scheduled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True, index=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Seed customer_id=1 for existing single-tenant data backfill
    op.execute(
        sa.text(
            "INSERT INTO customers (id, name, website_url, industry, status, created_at, updated_at) "
            "VALUES (1, 'Example.com (Demo Site)', 'https://example.com/', 'Marketing / SaaS', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    )
    op.execute(
        sa.text(
            "INSERT INTO customer_integrations (customer_id, seo_live, google_ads_live, meta_ads_live, content_live, "
            "seo_provider_enabled, wordpress_enabled, geo_live, gsc_site_url, seo_provider, updated_at) "
            "VALUES (1, true, false, false, false, false, false, false, 'https://example.com/', 'semrush', CURRENT_TIMESTAMP)"
        )
    )

    # Add customer_id FK to existing per-tenant tables and backfill to customer_id=1
    for tbl in ("client_workspaces", "proposals", "audit_logs", "metric_snapshots"):
        with op.batch_alter_table(tbl) as batch_op:
            batch_op.add_column(sa.Column("customer_id", sa.Integer(), nullable=True))
        op.execute(sa.text(f"UPDATE {tbl} SET customer_id = 1 WHERE customer_id IS NULL"))
        with op.batch_alter_table(tbl) as batch_op:
            batch_op.alter_column("customer_id", existing_type=sa.Integer(), nullable=False)
            batch_op.create_foreign_key(f"fk_{tbl}_customer_id", "customers", ["customer_id"], ["id"], ondelete="CASCADE")
            batch_op.create_index(f"ix_{tbl}_customer_id", ["customer_id"])


def downgrade() -> None:
    for tbl in ("metric_snapshots", "audit_logs", "proposals", "client_workspaces"):
        with op.batch_alter_table(tbl) as batch_op:
            batch_op.drop_index(f"ix_{tbl}_customer_id")
            batch_op.drop_constraint(f"fk_{tbl}_customer_id", type_="foreignkey")
            batch_op.drop_column("customer_id")

    op.drop_table("run_history")
    op.drop_table("customer_integrations")
    op.drop_table("customers")
