"""Initial schema for client_workspaces, proposals, audit_logs, and metric_snapshots.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "client_workspaces",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("site_url", sa.String(length=512), nullable=True),
        sa.Column("ga4_property_id", sa.String(length=128), nullable=True),
        sa.Column("gbp_location_id", sa.String(length=255), nullable=True),
        sa.Column("trustpilot_business_unit_id", sa.String(length=255), nullable=True),
        sa.Column("target_cpa", sa.Float(), nullable=True),
        sa.Column("target_roas", sa.Float(), nullable=True),
        sa.Column("is_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("paused_channels", sa.JSON(), nullable=True),
        sa.Column("playbook_config", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "proposals",
        sa.Column("proposal_id", sa.String(length=64), primary_key=True),
        sa.Column("thread_id", sa.String(length=128), nullable=False, index=True),
        sa.Column("client_id", sa.String(length=64), nullable=False, index=True),
        sa.Column("agent_name", sa.String(length=128), nullable=False, index=True),
        sa.Column("channel", sa.String(length=64), nullable=False, index=True),
        sa.Column("action_type", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("before_state", sa.JSON(), nullable=True),
        sa.Column("after_state", sa.JSON(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("impact_estimate", sa.String(length=512), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("mock", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=32), nullable=False, index=True),
        sa.Column("decided_by", sa.String(length=128), nullable=True),
        sa.Column("decision_notes", sa.Text(), nullable=True),
        sa.Column("execution_result", sa.JSON(), nullable=True),
        sa.Column("telegram_message_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("event_type", sa.String(length=64), nullable=False, index=True),
        sa.Column("client_id", sa.String(length=64), nullable=False, index=True),
        sa.Column("agent_name", sa.String(length=128), nullable=False, index=True),
        sa.Column("proposal_id", sa.String(length=64), nullable=True, index=True),
        sa.Column("thread_id", sa.String(length=128), nullable=True, index=True),
        sa.Column("actor", sa.String(length=128), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("before_metrics", sa.JSON(), nullable=True),
        sa.Column("after_metrics", sa.JSON(), nullable=True),
        sa.Column("mock", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True, index=True),
    )

    op.create_table(
        "metric_snapshots",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("client_id", sa.String(length=64), nullable=False, index=True),
        sa.Column("source", sa.String(length=64), nullable=False, index=True),
        sa.Column("dimension_key", sa.String(length=512), nullable=False, index=True),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True, index=True),
    )


def downgrade() -> None:
    op.drop_table("metric_snapshots")
    op.drop_table("audit_logs")
    op.drop_table("proposals")
    op.drop_table("client_workspaces")
