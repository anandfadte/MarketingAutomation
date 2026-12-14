"""Tests for Phase 0/1A core approval gate, audit log, and Telegram channel."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agents.orchestrator import resume_proposal_decision, run_agent_workflow
from api.main import app
from connectors.telegram import TelegramApprovalConnector
from core.approval import get_proposal
from core.audit_log import list_audit_logs
from core.state import Proposal, ProposalStatus


def test_telegram_formatting_labels_demo_vs_live():
    live_prop = Proposal(
        client_id="acme",
        agent_name="seo_visibility_agent",
        channel="seo",
        action_type="onpage_update",
        title="Update /pricing title",
        summary="Improve CTR",
        before_state={"title_tag": "Pricing"},
        after_state={"title_tag": "Pricing Plans | Acme"},
        mock=False,
    )
    demo_prop = Proposal(
        client_id="acme",
        agent_name="google_ads_agent",
        channel="google_ads",
        action_type="budget_reallocation",
        title="[DEMO DATA] Shift budget",
        summary="Shift $37.50/day",
        before_state={"budget": 150.0},
        after_state={"budget": 112.5},
        mock=True,
    )

    live_msg = TelegramApprovalConnector.format_proposal_message(live_prop)
    demo_msg = TelegramApprovalConnector.format_proposal_message(demo_prop)

    assert "[DEMO DATA]" not in live_msg
    assert "title_tag: Pricing -&gt; Pricing Plans | Acme" in live_msg
    assert "<b>[Customer #1]</b>" in live_msg
    assert "[DEMO DATA]" in demo_msg
    assert "demo/mock data" in demo_msg


def test_approval_loop_pause_telegram_webhook_resume_and_audit():
    # Trigger Google Ads skeleton via workflow -> pauses at interrupt()
    run_res = run_agent_workflow(target_agent="google_ads", client_id="acme-corp")
    assert run_res["status"] == "awaiting_approval"
    assert run_res["interrupted"] is True
    assert len(run_res["proposals"]) == 1

    proposal_id = run_res["proposals"][0]["proposal_id"]
    stored = get_proposal(proposal_id)
    assert stored is not None
    assert stored["status"] == ProposalStatus.PENDING.value
    assert stored["mock"] is True

    # Simulate Telegram inline Approve button callback via FastAPI webhook
    client = TestClient(app)
    resp = client.post(
        "/webhooks/telegram",
        json={
            "update_id": 10001,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 42, "username": "anand"},
                "data": f"approve:{proposal_id}",
            },
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["decision"] == "approve"
    assert body["graph_resumed"] is True

    final_prop = get_proposal(proposal_id)
    assert final_prop is not None
    assert final_prop["status"] == ProposalStatus.EXECUTED.value
    assert final_prop["decided_by"] == "telegram:anand"
    assert final_prop["execution_result"]["mock"] is True

    logs = list_audit_logs(proposal_id=proposal_id)
    events = {l["event_type"] for l in logs}
    assert "proposal_created" in events
    assert "proposal_approved" in events
    assert "proposal_executed" in events


def test_proposal_rejection_skips_execution():
    run_res = run_agent_workflow(target_agent="meta_ads", client_id="acme-corp")
    proposal_id = run_res["proposals"][0]["proposal_id"]
    thread_id = run_res["thread_id"]

    client = TestClient(app)
    resp = client.post(
        f"/proposals/{proposal_id}/decide",
        json={"decision": "reject", "actor": "agency_lead", "notes": "Hold creative budget this week"},
    )
    assert resp.status_code == 200
    final_prop = resp.json()["proposal"]
    assert final_prop["status"] == ProposalStatus.REJECTED.value
    assert final_prop["execution_result"] is None

    # Resuming an already-completed thread cleanly returns None
    assert resume_proposal_decision(thread_id=thread_id, proposal_id=proposal_id, decision="reject") is None
