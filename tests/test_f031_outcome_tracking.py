"""Tests for F031 — 7d/14d GSC CTR & position outcome tracking for approved onpage_update proposals."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from api.main import app
from connectors.telegram import TelegramApprovalConnector
from core.outcomes import run_onpage_outcome_tracking
from core.state import ProposalStatus
from db.database import get_db
from db.models import MetricSnapshot, ProposalRecord


def test_f031_onpage_outcome_tracking_before_7d_14d_and_telegram(monkeypatch):
    sent_summaries: list[tuple[str, str]] = []

    def fake_send_outcome_sync(self, *, customer_name: str, summary_text: str, chat_id=None):
        sent_summaries.append((customer_name, summary_text))
        return 9001

    monkeypatch.setattr(TelegramApprovalConnector, "send_outcome_summary_sync", fake_send_outcome_sync)

    client = TestClient(app)
    run = client.post(
        "/agents/seo-visibility/weekly-digest",
        json={
            "customer_id": 1,
            "params": {
                "site_url": "https://example.com/",
                "urls": ["https://example.com/pricing"],
                "gsc_data_override": {
                    "configured": True,
                    "current_queries": [
                        {
                            "query": "marketing automation pricing",
                            "page": "https://example.com/pricing",
                            "clicks": 18,
                            "impressions": 2000,
                            "ctr": 0.009,
                            "position": 9.4,
                        }
                    ],
                    "previous_queries": [],
                    "decay_baseline_queries": [],
                    "sitemaps": [],
                    "url_inspections": [],
                    "errors": [],
                },
                "pagespeed_data_override": {"configured": True, "results": [], "errors": []},
                "crawl_data_override": {
                    "pages": {
                        "https://example.com/pricing": {
                            "url": "https://example.com/pricing",
                            "title": "Pricing",
                            "meta_description": "See plans",
                            "h1": "Pricing",
                            "text_snippet": "pricing",
                        }
                    },
                    "inbound_links": {},
                    "redirect_chains": [],
                    "duplicates": [],
                    "orphan_pages": [],
                    "errors": [],
                },
                "gbp_data_override": {"configured": True, "listing": None, "reviews": []},
                "trustpilot_data_override": {"configured": True, "reviews": []},
            },
        },
    ).json()

    onpage_prop = next(p for p in run["proposals"] if p["action_type"] == "onpage_update")
    pid = onpage_prop["proposal_id"]

    dec = client.post(f"/proposals/{pid}/decide", json={"decision": "approve", "actor": "anand"}).json()
    assert dec["proposal"]["status"] == ProposalStatus.APPROVED_MANUAL.value

    # Verify 'before' snapshot was captured on execution
    with get_db() as db:
        prop_rec = db.get(ProposalRecord, pid)
        assert prop_rec is not None
        exec_time = prop_rec.updated_at or datetime.now(timezone.utc)
        if exec_time.tzinfo is None:
            exec_time = exec_time.replace(tzinfo=timezone.utc)
        before_rows = db.query(MetricSnapshot).filter(MetricSnapshot.source == "onpage_outcome_before").all()
        assert len(before_rows) == 1
        assert before_rows[0].metrics["ctr"] == 0.009
        assert before_rows[0].metrics["position"] == 9.4

    # Day +3: too early -> no follow-up snapshots recorded
    early = run_onpage_outcome_tracking(
        as_of=exec_time + timedelta(days=3),
        gsc_rows_override={1: [{"page": "https://example.com/pricing", "clicks": 25, "impressions": 2000, "ctr": 0.0125, "position": 8.0}]},
    )
    assert early == []

    # Day +7: records +7d snapshot and updates audit log (no 14d Telegram summary yet)
    day7 = run_onpage_outcome_tracking(
        as_of=exec_time + timedelta(days=7, hours=1),
        gsc_rows_override={1: [{"page": "https://example.com/pricing", "clicks": 36, "impressions": 2000, "ctr": 0.018, "position": 6.8}]},
    )
    assert len(day7) == 1
    assert day7[0]["stage"] == "7d"
    assert day7[0]["after"]["ctr"] == 0.018
    assert sent_summaries == []

    # Idempotency check at Day +7: re-running does NOT duplicate +7d snapshot
    assert run_onpage_outcome_tracking(
        as_of=exec_time + timedelta(days=7, hours=2),
        gsc_rows_override={1: [{"page": "https://example.com/pricing", "clicks": 36, "impressions": 2000, "ctr": 0.018, "position": 6.8}]},
    ) == []

    # Day +14: records +14d snapshot, writes delta to audit log, and sends Telegram summary
    day14 = run_onpage_outcome_tracking(
        as_of=exec_time + timedelta(days=14, hours=1),
        gsc_rows_override={1: [{"page": "https://example.com/pricing", "clicks": 48, "impressions": 2000, "ctr": 0.024, "position": 5.1}]},
    )
    assert len(day14) == 1
    assert day14[0]["stage"] == "14d"
    assert day14[0]["telegram_sent"] is True
    assert len(sent_summaries) == 1
    assert "Title update on /pricing → CTR rose from 0.9% to 2.4%" in sent_summaries[0][1]

    # Audit logs & /history payload contain before, +7d, and +14d snapshots + deltas
    logs = client.get("/audit-logs", params={"proposal_id": pid}).json()
    exec_entry = next(l for l in logs if l["event_type"] == "proposal_approved_manual")
    assert exec_entry["before_metrics"]["ctr"] == 0.009
    assert exec_entry["after_metrics"]["ctr"] == 0.024
    assert exec_entry["after_metrics"]["ctr_delta"] == 0.015
    assert set(exec_entry["outcome_snapshots"].keys()) == {"before", "7d", "14d"}

    # Manual scheduler endpoint works cleanly
    sched_res = client.post("/scheduler/run-outcome-tracking")
    assert sched_res.status_code == 200
