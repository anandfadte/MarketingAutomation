"""Outcome tracking service for approved onpage_update proposals (+7d and +14d GSC follow-ups)."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import desc, select

from core.audit_log import log_event
from core.customers import build_customer_connectors, get_customer
from db.database import get_db
from db.models import AuditLogRecord, Customer, MetricSnapshot, ProposalRecord

logger = logging.getLogger(__name__)

OUTCOME_SOURCES = {
    "before": "onpage_outcome_before",
    "7d": "onpage_outcome_7d",
    "14d": "onpage_outcome_14d",
}


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _short_path(url: str) -> str:
    parsed = urlparse(url)
    return parsed.path or "/"


def _snapshot_key(proposal_id: str, page_url: str) -> str:
    return f"{proposal_id}|{page_url}"


def _extract_baseline_from_proposal(prop: ProposalRecord) -> dict[str, Any]:
    payload = prop.payload or {}
    before_state = prop.before_state or {}
    page_url = payload.get("url") or before_state.get("url") or ""

    ctr = payload.get("baseline_ctr")
    position = payload.get("baseline_position")
    clicks = payload.get("baseline_clicks", 0)
    impressions = payload.get("baseline_impressions", 0)

    # Fallback: look up latest gsc_query snapshots for this page if baseline wasn't stored in payload
    if ctr is None or position is None:
        with get_db() as db:
            rows = db.scalars(
                select(MetricSnapshot)
                .where(
                    MetricSnapshot.customer_id == prop.customer_id,
                    MetricSnapshot.source == "gsc_query",
                )
                .order_by(desc(MetricSnapshot.captured_at))
                .limit(100)
            ).all()
            matched = [
                r.metrics for r in rows
                if r.metrics and _normalize_url(r.metrics.get("page", "")) == _normalize_url(page_url)
            ]
            if matched:
                total_imp = sum(float(m.get("impressions", 0) or 0) for m in matched)
                total_clicks = sum(float(m.get("clicks", 0) or 0) for m in matched)
                ctr = round(total_clicks / total_imp, 4) if total_imp > 0 else 0.0
                weight_sum = sum(float(m.get("position", 0) or 0) * max(float(m.get("impressions", 0) or 0), 1.0) for m in matched)
                weight_den = sum(max(float(m.get("impressions", 0) or 0), 1.0) for m in matched)
                position = round(weight_sum / weight_den, 2) if weight_den > 0 else 0.0
                clicks = total_clicks
                impressions = total_imp

    return {
        "proposal_id": prop.proposal_id,
        "stage": "before",
        "url": page_url,
        "ctr": round(float(ctr or 0.0), 4),
        "position": round(float(position or 0.0), 2),
        "clicks": float(clicks or 0),
        "impressions": float(impressions or 0),
        "captured_at": _ensure_utc(prop.updated_at or prop.created_at).isoformat(),
    }


def _save_outcome_snapshot(
    *,
    customer_id: int,
    client_id: str,
    proposal_id: str,
    page_url: str,
    stage: str,
    metrics: dict[str, Any],
) -> None:
    source = OUTCOME_SOURCES[stage]
    dim_key = _snapshot_key(proposal_id, page_url)
    with get_db() as db:
        existing = db.scalars(
            select(MetricSnapshot).where(
                MetricSnapshot.customer_id == customer_id,
                MetricSnapshot.source == source,
                MetricSnapshot.dimension_key == dim_key,
            )
        ).first()
        if existing is None:
            db.add(
                MetricSnapshot(
                    customer_id=customer_id,
                    client_id=client_id,
                    source=source,
                    dimension_key=dim_key,
                    metrics=metrics,
                )
            )
        else:
            existing.metrics = metrics


def _get_existing_stages(customer_id: int, proposal_id: str, page_url: str) -> dict[str, dict[str, Any]]:
    dim_key = _snapshot_key(proposal_id, page_url)
    rev_sources = {v: k for k, v in OUTCOME_SOURCES.items()}
    with get_db() as db:
        rows = db.scalars(
            select(MetricSnapshot).where(
                MetricSnapshot.customer_id == customer_id,
                MetricSnapshot.source.in_(list(OUTCOME_SOURCES.values())),
                MetricSnapshot.dimension_key == dim_key,
            )
        ).all()
        return {rev_sources[r.source]: dict(r.metrics or {}) for r in rows if r.source in rev_sources}


def _update_execution_audit_entry(
    *,
    proposal_id: str,
    before_snapshot: dict[str, Any],
    after_snapshot: dict[str, Any],
    all_snapshots: dict[str, dict[str, Any]],
) -> None:
    """Populate before_metrics and after_metrics (+ deltas) on the proposal's execution audit log entry."""
    ctr_delta = round(float(after_snapshot["ctr"]) - float(before_snapshot["ctr"]), 4)
    pos_delta = round(float(after_snapshot["position"]) - float(before_snapshot["position"]), 2)
    after_payload = {
        **after_snapshot,
        "ctr_delta": ctr_delta,
        "position_delta": pos_delta,
        "snapshots": all_snapshots,
    }

    with get_db() as db:
        stmt = (
            select(AuditLogRecord)
            .where(
                AuditLogRecord.proposal_id == proposal_id,
                AuditLogRecord.event_type.in_(["proposal_executed", "proposal_approved_manual"]),
            )
            .order_by(desc(AuditLogRecord.created_at))
            .limit(1)
        )
        exec_log = db.scalars(stmt).first()
        if exec_log is not None:
            exec_log.before_metrics = {**(exec_log.before_metrics or {}), **before_snapshot}
            exec_log.after_metrics = after_payload


def record_before_outcome_snapshot(*, proposal_id: str) -> dict[str, Any] | None:
    """Capture and persist the baseline ('before') GSC CTR/position snapshot for an executed onpage_update."""
    with get_db() as db:
        prop = db.get(ProposalRecord, proposal_id)
        if prop is None or prop.action_type != "onpage_update":
            return None
        baseline = _extract_baseline_from_proposal(prop)
        page_url = baseline["url"]
        customer_id = prop.customer_id
        client_id = prop.client_id

    _save_outcome_snapshot(
        customer_id=customer_id,
        client_id=client_id,
        proposal_id=proposal_id,
        page_url=page_url,
        stage="before",
        metrics=baseline,
    )
    with get_db() as db:
        stmt = (
            select(AuditLogRecord)
            .where(
                AuditLogRecord.proposal_id == proposal_id,
                AuditLogRecord.event_type.in_(["proposal_executed", "proposal_approved_manual"]),
            )
            .order_by(desc(AuditLogRecord.created_at))
            .limit(1)
        )
        exec_log = db.scalars(stmt).first()
        if exec_log is not None:
            exec_log.before_metrics = {**(exec_log.before_metrics or {}), **baseline}
    return baseline


def fetch_page_gsc_metrics(
    *,
    customer_id: int,
    site_url: str,
    page_url: str,
    end_date: date,
    gsc_rows_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Pull 7-day GSC CTR and average position for a specific page URL."""
    rows: list[dict[str, Any]]
    if gsc_rows_override is not None:
        rows = gsc_rows_override
    else:
        bundle = build_customer_connectors(customer_id)
        gsc_conn = bundle["gsc_ga4"]
        if not gsc_conn.is_configured():
            return None
        target_site = site_url or gsc_conn.site_url
        if not target_site:
            return None
        start_d = end_date - timedelta(days=6)
        rows = gsc_conn.fetch_search_analytics(
            site_url=target_site,
            start_date=start_d,
            end_date=end_date,
            dimensions=["page"],
            row_limit=500,
        )

    target_norm = _normalize_url(page_url)
    matched = [r for r in rows if _normalize_url(r.get("page", "")) == target_norm]
    if not matched:
        return None

    total_clicks = sum(float(r.get("clicks", 0) or 0) for r in matched)
    total_imp = sum(float(r.get("impressions", 0) or 0) for r in matched)
    if total_imp > 0:
        ctr = round(total_clicks / total_imp, 4)
        pos_num = sum(float(r.get("position", 0) or 0) * max(float(r.get("impressions", 0) or 0), 1.0) for r in matched)
        pos_den = sum(max(float(r.get("impressions", 0) or 0), 1.0) for r in matched)
        avg_pos = round(pos_num / pos_den, 2)
    else:
        ctr = round(sum(float(r.get("ctr", 0) or 0) for r in matched) / len(matched), 4)
        avg_pos = round(sum(float(r.get("position", 0) or 0) for r in matched) / len(matched), 2)

    return {
        "url": page_url,
        "ctr": ctr,
        "position": avg_pos,
        "clicks": total_clicks,
        "impressions": total_imp,
    }


def format_14d_outcome_summary(*, page_url: str, before: dict[str, Any], after_14d: dict[str, Any]) -> str:
    """Format concise Telegram summary when the 14-day snapshot completes."""
    path = _short_path(page_url)
    b_ctr = round(float(before.get("ctr", 0.0)) * 100, 1)
    a_ctr = round(float(after_14d.get("ctr", 0.0)) * 100, 1)
    b_pos = round(float(before.get("position", 0.0)), 1)
    a_pos = round(float(after_14d.get("position", 0.0)), 1)

    verb = "rose" if a_ctr > b_ctr else ("held steady" if a_ctr == b_ctr else "shifted")
    if a_ctr == b_ctr:
        ctr_part = f"CTR held at {a_ctr}%"
    else:
        ctr_part = f"CTR {verb} from {b_ctr}% to {a_ctr}%"
    pos_part = f" (avg pos {b_pos} -> {a_pos})" if (b_pos > 0 and a_pos > 0) else ""
    return f"Title update on {path} → {ctr_part}{pos_part}"


def run_onpage_outcome_tracking(
    *,
    as_of: datetime | None = None,
    gsc_rows_override: dict[int, list[dict[str, Any]]] | list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Check approved onpage_update proposals and record +7d / +14d GSC CTR & position snapshots."""
    now = _ensure_utc(as_of)
    # GSC search analytics lags ~2 days
    gsc_end_date = (now - timedelta(days=2)).date()

    with get_db() as db:
        proposals = db.scalars(
            select(ProposalRecord).where(
                ProposalRecord.action_type == "onpage_update",
                ProposalRecord.status.in_(["executed", "approved_manual"]),
            )
        ).all()
        cust_map = {c.id: c for c in db.scalars(select(Customer)).all()}

    from connectors.telegram import TelegramApprovalConnector

    tg = TelegramApprovalConnector()
    processed: list[dict[str, Any]] = []

    for prop in proposals:
        cust = cust_map.get(prop.customer_id)
        if cust and cust.status == "paused":
            continue

        page_url = (prop.payload or {}).get("url") or (prop.before_state or {}).get("url") or ""
        if not page_url:
            continue

        executed_at = _ensure_utc(prop.updated_at or prop.created_at)
        elapsed_days = (now - executed_at).total_seconds() / 86400.0

        stages = _get_existing_stages(prop.customer_id, prop.proposal_id, page_url)
        if "before" not in stages:
            baseline = _extract_baseline_from_proposal(prop)
            _save_outcome_snapshot(
                customer_id=prop.customer_id,
                client_id=prop.client_id,
                proposal_id=prop.proposal_id,
                page_url=page_url,
                stage="before",
                metrics=baseline,
            )
            stages["before"] = baseline

        before_snap = stages["before"]
        due_stages: list[str] = []
        if elapsed_days >= 7.0 and "7d" not in stages:
            due_stages.append("7d")
        if elapsed_days >= 14.0 and "14d" not in stages:
            due_stages.append("14d")

        if not due_stages:
            continue

        override_rows: list[dict[str, Any]] | None = None
        if isinstance(gsc_rows_override, dict):
            override_rows = gsc_rows_override.get(prop.customer_id)
        elif isinstance(gsc_rows_override, list):
            override_rows = gsc_rows_override

        site_url = cust.website_url if cust else ""
        metrics = fetch_page_gsc_metrics(
            customer_id=prop.customer_id,
            site_url=site_url,
            page_url=page_url,
            end_date=gsc_end_date,
            gsc_rows_override=override_rows,
        )
        if metrics is None:
            continue

        cust_name = cust.name if cust else f"Customer #{prop.customer_id}"
        for stage in due_stages:
            snap = {
                "proposal_id": prop.proposal_id,
                "stage": stage,
                **metrics,
                "captured_at": now.isoformat(),
            }
            _save_outcome_snapshot(
                customer_id=prop.customer_id,
                client_id=prop.client_id,
                proposal_id=prop.proposal_id,
                page_url=page_url,
                stage=stage,
                metrics=snap,
            )
            stages[stage] = snap
            _update_execution_audit_entry(
                proposal_id=prop.proposal_id,
                before_snapshot=before_snap,
                after_snapshot=snap,
                all_snapshots=stages,
            )

            b_ctr_pct = round(float(before_snap["ctr"]) * 100, 1)
            a_ctr_pct = round(float(snap["ctr"]) * 100, 1)
            log_event(
                event_type=f"outcome_snapshot_{stage}",
                customer_id=prop.customer_id,
                client_id=prop.client_id,
                agent_name="seo_visibility_agent",
                proposal_id=prop.proposal_id,
                thread_id=prop.thread_id,
                actor="scheduler",
                summary=(
                    f"[{cust_name}] +{stage} outcome for {_short_path(page_url)}: "
                    f"CTR {b_ctr_pct}% -> {a_ctr_pct}%, avg pos {before_snap['position']} -> {snap['position']}."
                ),
                details={"stage": stage, "url": page_url, "snapshots": stages},
                before_metrics=before_snap,
                after_metrics={**snap, "snapshots": stages},
                mock=prop.mock,
            )

            telegram_sent = False
            telegram_msg = ""
            if stage == "14d":
                telegram_msg = format_14d_outcome_summary(page_url=page_url, before=before_snap, after_14d=snap)
                msg_id = tg.send_outcome_summary_sync(customer_name=cust_name, summary_text=telegram_msg)
                telegram_sent = msg_id is not None

            processed.append(
                {
                    "proposal_id": prop.proposal_id,
                    "customer_id": prop.customer_id,
                    "customer_name": cust_name,
                    "stage": stage,
                    "url": page_url,
                    "before": before_snap,
                    "after": snap,
                    "telegram_summary": telegram_msg or None,
                    "telegram_sent": telegram_sent,
                }
            )

    return processed


def get_outcome_snapshots_for_proposals(proposal_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Return {proposal_id: {'before': ..., '7d': ..., '14d': ...}} for /history rendering."""
    if not proposal_ids:
        return {}
    rev_sources = {v: k for k, v in OUTCOME_SOURCES.items()}
    with get_db() as db:
        rows = db.scalars(
            select(MetricSnapshot).where(MetricSnapshot.source.in_(list(OUTCOME_SOURCES.values())))
        ).all()

    by_pid: dict[str, dict[str, Any]] = {}
    pid_set = set(proposal_ids)
    for r in rows:
        metrics = r.metrics or {}
        pid = metrics.get("proposal_id") or (r.dimension_key.split("|", 1)[0] if "|" in r.dimension_key else "")
        if pid in pid_set and r.source in rev_sources:
            by_pid.setdefault(pid, {})[rev_sources[r.source]] = metrics
    return by_pid
