"""Pages and API for ad diagnosis from exports and for page drafts."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from api.features import _customer, _page
from core import ads_analysis, ai_visibility, content_studio, google_ads_sync
from core.approval import get_proposal, is_client_paused, list_proposals

router = APIRouter()

for _path, _file in (("/ads", "ads.html"), ("/content", "content.html")):
    router.add_api_route(_path, lambda f=_file: _page(f), methods=["GET"], include_in_schema=False,
                         response_class=HTMLResponse)


class ExportUpload(BaseModel):
    text: str = Field(..., max_length=ads_analysis.MAX_CHARS)
    filename: str = Field(default="", max_length=200)
    target_cpa: float | None = Field(default=None, gt=0)


class SampleRequest(BaseModel):
    platform: str = Field(..., pattern="^(google|meta)$")


def _import(customer_id: int, platform_hint: str | None, **options: Any) -> dict[str, Any]:
    _customer(customer_id)
    try:
        platform = platform_hint or ads_analysis.parse_export(options["text"])["platform"]
        if is_client_paused(f"customer-{customer_id}", f"{platform}_ads", customer_id=customer_id):
            raise HTTPException(status_code=409, detail="This client or ad channel is paused.")
        return ads_analysis.import_export(customer_id, **options)
    except ads_analysis.ExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/customers/{customer_id}/ads/exports")
def upload_export(customer_id: int, body: ExportUpload) -> dict[str, Any]:
    return _import(customer_id, None, text=body.text, filename=body.filename, target_cpa=body.target_cpa)


@router.post("/api/customers/{customer_id}/ads/sample")
def try_sample(customer_id: int, body: SampleRequest) -> dict[str, Any]:
    return _import(customer_id, body.platform, text=ads_analysis.SAMPLES[body.platform],
                   filename=f"sample-{body.platform}.csv", is_sample=True)


class AdAccountChoice(BaseModel):
    account_id: str = Field(default="", max_length=20)


def _google(call):
    try:
        return call()
    except google_ads_sync.GoogleAdsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/google-ads/accounts")
def google_ads_accounts() -> list[dict[str, str]]:
    return _google(google_ads_sync.accounts)


@router.put("/api/customers/{customer_id}/google-ads/account")
def choose_google_ads_account(customer_id: int, body: AdAccountChoice) -> dict[str, str]:
    _customer(customer_id)
    return _google(lambda: google_ads_sync.choose_account(customer_id, body.account_id))


@router.post("/api/customers/{customer_id}/google-ads/sync")
def pull_google_ads(customer_id: int) -> dict[str, Any]:
    _customer(customer_id)
    if is_client_paused(f"customer-{customer_id}", "google_ads", customer_id=customer_id):
        raise HTTPException(status_code=409, detail="This client or ad channel is paused.")
    return _google(lambda: google_ads_sync.sync(customer_id))


@router.delete("/api/google-ads/connection")
def disconnect_google_ads() -> dict[str, bool]:
    google_ads_sync.disconnect()
    return {"connected": False}


@router.get("/api/customers/{customer_id}/ads")
def read_ads(customer_id: int) -> dict[str, Any]:
    _customer(customer_id)
    actions = [
        {k: p[k] for k in ("proposal_id", "title", "summary", "status", "mock", "action_type", "after_state")}
        | {"report_id": p["payload"].get("report_id"), "platform": p["payload"].get("platform"),
           "kind": p["payload"].get("kind"),
           "message": (p["execution_result"] or {}).get("message", "")}
        for p in list_proposals(customer_id=customer_id, agent_name=ads_analysis.AGENT_NAME, limit=100)
    ]
    return {"reports": ads_analysis.latest_reports(customer_id), "actions": actions,
            "google_ads": google_ads_sync.status(customer_id)}


@router.get("/api/ads/reports/{report_id}/negatives.csv")
def negatives_file(report_id: str) -> Response:
    """Only the terms of the approved action, once it has been approved."""
    report = ads_analysis.get_report(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    approved = [p for p in list_proposals(customer_id=report["customer_id"], agent_name=ads_analysis.AGENT_NAME, limit=200)
                if p["action_type"] == "ads_negative_keywords" and p["payload"].get("report_id") == report_id
                and p["status"] in ("approved", "approved_manual", "executed")]
    if not approved:
        raise HTTPException(status_code=409, detail="Approve the keyword action first.")
    terms = str(approved[0]["after_state"].get("negative_keywords", "")).splitlines()
    return Response(ads_analysis.negatives_csv(report, terms), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=negative-keywords.csv"})


class PageRequest(BaseModel):
    question: str = Field(..., max_length=300)
    source: str = Field(default="ai_search", pattern="^(ai_search|ad_search|manual)$")


@router.get("/api/customers/{customer_id}/content")
def read_content(customer_id: int) -> dict[str, Any]:
    _customer(customer_id)
    items = content_studio.opportunities(customer_id)
    for item in items:
        if item["draft"]:
            proposal = get_proposal(item["draft"]["proposal_id"])
            item["draft"]["after"] = proposal["after_state"]
            item["draft"]["named_before"] = proposal["payload"].get("named_before")
    return {"items": items, "can_ask": bool(ai_visibility.configured_engines())}


@router.post("/api/customers/{customer_id}/content/drafts")
def create_draft(customer_id: int, body: PageRequest) -> dict[str, Any]:
    _customer(customer_id)
    try:
        return content_studio.draft_page(customer_id, body.question, body.source)
    except content_studio.AlreadyDrafted as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/customers/{customer_id}/content/drafts/{proposal_id}/recheck")
def recheck_draft(customer_id: int, proposal_id: str) -> dict[str, Any]:
    _customer(customer_id)
    try:
        return content_studio.recheck(customer_id, proposal_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Page draft not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/content/{proposal_id}/page.html")
def download_page(proposal_id: str) -> Response:
    proposal = get_proposal(proposal_id)
    if proposal is None or proposal["action_type"] != content_studio.ACTION:
        raise HTTPException(status_code=404, detail="Page draft not found.")
    if proposal["status"] not in ("approved", "approved_manual", "executed"):
        raise HTTPException(status_code=409, detail="Approve the page before downloading it.")
    return Response(content_studio.page_document(proposal["after_state"]), media_type="text/html",
                    headers={"Content-Disposition": "attachment; filename=page.html",
                             "Content-Security-Policy": "sandbox"})
