"""Pages and API for the post-MVP features: audit, brand rules, action center, value ledger, AI visibility, agent."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from core import account_manager, action_center, ai_visibility, brand, impact
from core.approval import get_proposal, mark_proposal_executed
from core.audit_log import log_event
from core.config import get_settings
from core.customers import create_customer, get_customer, list_customers
from core.llm import llm_status
from core.site_audit import CATEGORIES, AuditError, run_audit
from core.state import ProposalStatus
from db.database import get_db
from db.models import SiteAudit

router = APIRouter()
_DIR = Path(__file__).resolve().parent


def _page(filename: str) -> HTMLResponse:
    content = (_DIR / filename).read_text(encoding="utf-8")
    return HTMLResponse(content.replace("{{APP_NAME}}", html.escape(get_settings().app_name)))


def _customer(customer_id: int) -> dict[str, Any]:
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail="Customer not found.")
    return cust


for _path, _file in (("/audit", "audit.html"), ("/actions", "actions.html"), ("/brand", "brand.html"),
                     ("/impact", "impact.html"), ("/visibility", "visibility.html"), ("/brief", "brief.html")):
    router.add_api_route(_path, lambda f=_file: _page(f), methods=["GET"], include_in_schema=False,
                         response_class=HTMLResponse)


@router.get("/assets/features.css", include_in_schema=False)
def features_css() -> Response:
    return Response((_DIR / "features.css").read_text(encoding="utf-8"), media_type="text/css")


@router.get("/assets/features.js", include_in_schema=False)
def features_js() -> Response:
    return Response((_DIR / "features.js").read_text(encoding="utf-8"), media_type="application/javascript")


# ── Instant audit ─────────────────────────────────────────────────────
class AuditRequest(BaseModel):
    url: str = Field(..., max_length=500)
    customer_id: int | None = None


def _audit_row(row: SiteAudit, *, full: bool = False) -> dict[str, Any]:
    data = {"id": row.id, "url": row.url, "domain": row.domain, "score": row.score, "customer_id": row.customer_id,
            "created_at": row.created_at.isoformat() if row.created_at else None}
    if full:
        data["result"] = row.result
    return data


def _audit(audit_id: str) -> dict[str, Any]:
    with get_db() as db:
        row = db.get(SiteAudit, audit_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Audit not found.")
        return _audit_row(row, full=True)


@router.post("/api/audits")
def create_audit(body: AuditRequest) -> dict[str, Any]:
    if body.customer_id is not None:
        _customer(body.customer_id)
    try:
        result = run_audit(body.url)
    except AuditError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with get_db() as db:
        row = SiteAudit(customer_id=body.customer_id, url=result["url"][:512], domain=result["domain"][:255],
                        score=result["score"], result=result)
        db.add(row)
        db.flush()
        return _audit_row(row, full=True)


@router.get("/api/audits")
def list_audits() -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.scalars(select(SiteAudit).order_by(desc(SiteAudit.created_at)).limit(30)).all()
        return [_audit_row(r) for r in rows]


@router.get("/api/audits/{audit_id}")
def read_audit(audit_id: str) -> dict[str, Any]:
    return _audit(audit_id)


@router.post("/api/audits/{audit_id}/onboard")
def onboard_from_audit(audit_id: str) -> dict[str, Any]:
    audit = _audit(audit_id)
    if audit["customer_id"]:
        raise HTTPException(status_code=409, detail="This site is already linked to a client.")
    cust = create_customer(name=audit["domain"], website_url=audit["url"], industry=None)
    with get_db() as db:
        db.get(SiteAudit, audit_id).customer_id = cust["id"]
    log_event(event_type="customer_onboarded", customer_id=cust["id"], client_id=f"customer-{cust['id']}",
              agent_name="system", actor="agency_admin",
              summary=f"Added '{cust['name']}' as a client from a site audit (score {audit['score']}/100).")
    return {"customer_id": cust["id"]}


_STATUS = {"pass": ("Passed", "#15803d"), "warn": ("Improve", "#b45309"), "fail": ("Fix", "#b91c1c")}


@router.get("/audit/report/{audit_id}", response_class=HTMLResponse, include_in_schema=False)
def audit_report(audit_id: str) -> HTMLResponse:
    """Printable report. Everything taken from the audited site is escaped."""
    r = _audit(audit_id)["result"]
    e = html.escape
    by_id = {c["id"]: c for c in r["checks"]}
    cats = "".join(f"<div class='box'><b>{e(str(r['category_scores'][c]))}</b><span>{e(c)}</span></div>" for c in CATEGORIES)
    top = "".join(f"<li><b>{e(by_id[i]['title'])}.</b> {e(by_id[i]['fix'])}</li>" for i in r["priorities"])
    sections = ""
    for cat in CATEGORIES:
        rows = ""
        for c in (c for c in r["checks"] if c["category"] == cat):
            label, colour = _STATUS[c["status"]]
            pages = "".join(f"<div class='url'>{e(u)}</div>" for u in c["pages"])
            fix = f"<div><i>{e(c['fix'])}</i></div>" if c["fix"] else ""
            rows += (f"<tr><td style='color:{colour};font-weight:700'>{label}</td>"
                     f"<td><b>{e(c['title'])}</b><div>{e(c['detail'])}</div>{fix}{pages}</td></tr>")
        sections += f"<h2>{e(cat)}</h2><table>{rows}</table>"
    return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Website audit: {e(r['domain'])}</title><style>
body{{font:14px/1.5 Arial,sans-serif;color:#111827;max-width:800px;margin:0 auto;padding:24px}}
h1{{margin:0}} h2{{margin:24px 0 8px;font-size:17px}} .muted{{color:#6b7280;font-size:12px}}
.score{{font-size:56px;font-weight:700;margin:12px 0 0}} .boxes{{display:flex;gap:8px;flex-wrap:wrap}}
.box{{border:1px solid #d1d5db;border-radius:8px;padding:10px 16px;text-align:center}} .box b{{display:block;font-size:22px}}
table{{width:100%;border-collapse:collapse}} td{{border-top:1px solid #e5e7eb;padding:8px 6px;vertical-align:top}}
td:first-child{{width:70px}} .url{{font-size:11px;color:#6b7280;word-break:break-all}}
button{{padding:8px 14px;cursor:pointer}} @media print{{button{{display:none}} tr{{break-inside:avoid}}}}
</style></head><body>
<button onclick="window.print()">Print or save as PDF</button>
<p class="muted">{e(get_settings().app_name)}</p><h1>Website audit: {e(r['domain'])}</h1>
<p class="muted">{e(r['url'])} &middot; {e(r['audited_at'][:10])} &middot; {len(r['pages_checked'])} page(s) checked</p>
<p class="score">{r['score']}<span class="muted"> / 100</span></p><div class="boxes">{cats}</div>
<h2>Fix these first</h2><ol>{top or '<li>Nothing urgent was found.</li>'}</ol>{sections}
<h2>What was not measured</h2><p>{e(r['not_measured'])}</p></body></html>""")


# ── Brand guardrails ──────────────────────────────────────────────────
class BrandUpdate(BaseModel):
    tone: str = ""
    audience: str = ""
    brand_names: list[str] = Field(default_factory=list)
    competitor_names: list[str] = Field(default_factory=list)
    banned_phrases: list[str] = Field(default_factory=list)
    caution_phrases: list[str] = Field(default_factory=list)
    block_risky_claims: bool = True


class TextCheck(BaseModel):
    text: str = Field(..., max_length=20000)


@router.get("/api/customers/{customer_id}/brand")
def read_brand(customer_id: int) -> dict[str, Any]:
    _customer(customer_id)
    return brand.get_profile(customer_id)


@router.put("/api/customers/{customer_id}/brand")
def write_brand(customer_id: int, body: BrandUpdate) -> dict[str, Any]:
    cust = _customer(customer_id)
    profile = brand.save_profile(customer_id, body.model_dump(exclude_unset=True))
    log_event(event_type="brand_rules_updated", customer_id=customer_id, client_id=f"customer-{customer_id}",
              agent_name="system", actor="agency_admin", summary=f"[{cust['name']}] Brand rules updated.")
    return profile


@router.post("/api/customers/{customer_id}/brand/check")
def test_text(customer_id: int, body: TextCheck) -> dict[str, Any]:
    _customer(customer_id)
    return brand.check_texts({"text": body.text}, brand.get_profile(customer_id))


# ── Action center ─────────────────────────────────────────────────────
@router.get("/api/actions")
def actions() -> dict[str, Any]:
    return action_center.build_action_queue()


@router.post("/proposals/{proposal_id}/mark-applied")
def mark_applied(proposal_id: str) -> dict[str, Any]:
    proposal = get_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found.")
    if proposal["status"] != ProposalStatus.APPROVED_MANUAL.value:
        raise HTTPException(status_code=409, detail="Only approved, not yet applied changes can be marked done.")
    return mark_proposal_executed(
        proposal_id=proposal_id, status=ProposalStatus.EXECUTED, actor="dashboard_user",
        execution_result={**(proposal["execution_result"] or {}), "applied_by_hand": True, "message": "Applied by hand."},
    )


# ── Proof-of-value ledger ─────────────────────────────────────────────
class Assumptions(BaseModel):
    minutes: dict[str, float] = Field(default_factory=dict)
    hourly_rate: float | None = Field(default=None, ge=0)
    currency: str = "Rs"


@router.get("/api/impact")
def read_impact(customer_id: int | None = None, days: int = Query(30, ge=1, le=365)) -> dict[str, Any]:
    if customer_id is not None:
        _customer(customer_id)
    return impact.build_ledger(customer_id=customer_id, days=days)


@router.put("/api/impact/assumptions")
def write_assumptions(body: Assumptions) -> dict[str, Any]:
    return impact.save_assumptions(body.minutes, body.hourly_rate, body.currency)


# ── AI visibility ─────────────────────────────────────────────────────
class PromptIn(BaseModel):
    text: str = Field(..., max_length=500)


class PastedAnswer(BaseModel):
    prompt: str = Field(..., max_length=500)
    engine: str
    answer: str = Field(..., max_length=20000)


@router.get("/api/customers/{customer_id}/visibility")
def read_visibility(customer_id: int) -> dict[str, Any]:
    _customer(customer_id)
    return {
        "prompts": ai_visibility.list_prompts(customer_id),
        "suggestions": ai_visibility.suggest_prompts(customer_id),
        "engines": ai_visibility.configured_engines(),
        "pasted_engines": ai_visibility.PASTED_ENGINES,
        "summary": ai_visibility.summary(customer_id),
    }


@router.post("/api/customers/{customer_id}/visibility/prompts")
def create_prompt(customer_id: int, body: PromptIn) -> list[dict[str, Any]]:
    _customer(customer_id)
    try:
        return ai_visibility.add_prompt(customer_id, body.text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/api/customers/{customer_id}/visibility/prompts/{prompt_id}")
def remove_prompt(customer_id: int, prompt_id: int) -> list[dict[str, Any]]:
    _customer(customer_id)
    return ai_visibility.delete_prompt(customer_id, prompt_id)


@router.post("/api/customers/{customer_id}/visibility/run")
def run_visibility(customer_id: int) -> dict[str, Any]:
    cust = _customer(customer_id)
    if cust["status"] == "paused":
        raise HTTPException(status_code=409, detail="This client is paused.")
    try:
        return ai_visibility.run_tracking(customer_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/customers/{customer_id}/visibility/paste")
def paste_answer(customer_id: int, body: PastedAnswer) -> dict[str, Any]:
    _customer(customer_id)
    try:
        return ai_visibility.record_pasted(customer_id, body.prompt, body.engine, body.answer)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── Account manager agent ─────────────────────────────────────────────
class AgentRunRequest(BaseModel):
    customer_id: int | None = None


class AgentSchedule(BaseModel):
    enabled: bool


def _next_run() -> str | None:
    if not account_manager.schedule_enabled():
        return None
    try:
        trigger = CronTrigger.from_crontab(get_settings().agent_cron, timezone="UTC")
    except ValueError:
        return None
    when = trigger.get_next_fire_time(None, datetime.now(timezone.utc))
    return when.isoformat() if when else None


@router.get("/api/brief")
def read_brief() -> dict[str, Any]:
    status = llm_status()
    return {**account_manager.brief(), "next_run_at": _next_run(),
            "ai": {k: status[k] for k in ("configured", "provider", "model", "warning", "last_error")}}


@router.post("/api/agent/run", status_code=202)
def run_agent(body: AgentRunRequest, tasks: BackgroundTasks) -> dict[str, Any]:
    """Start a run and return at once; the page asks /api/brief until it ends."""
    ids = [_customer(body.customer_id)["id"]] if body.customer_id else [c["id"] for c in list_customers()]
    if not account_manager.begin():
        raise HTTPException(status_code=409, detail="The agent is already running.")
    batch_id = str(uuid4())
    tasks.add_task(account_manager.run_batch, ids, trigger="manual", batch_id=batch_id)
    return {"batch_id": batch_id, "clients": len(ids)}


@router.get("/api/agent/runs")
def agent_runs(customer_id: int | None = None, limit: int = Query(30, ge=1, le=200)) -> list[dict[str, Any]]:
    return account_manager.list_runs(customer_id, limit)


@router.put("/api/agent/schedule")
def agent_schedule(body: AgentSchedule) -> dict[str, Any]:
    account_manager.set_schedule(body.enabled)
    return {"schedule_enabled": account_manager.schedule_enabled(), "next_run_at": _next_run()}
