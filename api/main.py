"""FastAPI service exposing multi-tenant customer onboarding, per-customer settings, agents, approvals, and audit log."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from agents.orchestrator import resume_proposal_decision, run_agent_workflow
from api.features import router as features_router
from api.growth import router as growth_router
from connectors.telegram import TelegramApprovalConnector
from core import google_ads_sync
from core.approval import ApprovalBlocked, ClientPaused, GuardrailBlocked, get_proposal, list_proposals, record_decision
from core.ai_visibility import summary as visibility_summary
from core.brand import check_draft
from core.impact import build_ledger
from core.audit_log import list_audit_logs, log_event
from core.auth import (
    SESSION_COOKIE_NAME,
    PORTAL_AUDIENCE,
    create_session_token,
    verify_agency_credentials,
    verify_session_token,
)
from core.config import get_settings
from core.customers import (
    build_customer_connectors,
    clear_customer_secret,
    create_customer,
    get_customer,
    get_customer_connector_health,
    get_customer_integrations,
    get_latest_run,
    list_customers,
    list_run_history,
    update_customer,
    update_customer_integrations,
)
from core.outcomes import run_onpage_outcome_tracking
from core.reports import (
    build_customer_weekly_report,
    create_report_share_token,
    send_report_email,
    verify_report_share_token,
)
from db.database import check_db_health, get_db, init_db
from db.models import ClientWorkspace

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_telegram_poller: TelegramApprovalConnector | None = None


def run_scheduled_weekly_digests_for_all_customers() -> list[dict[str, Any]]:
    """Run the weekly SEO & Visibility digest once per active customer with `seo_live=True`."""
    results: list[dict[str, Any]] = []
    tg = TelegramApprovalConnector()

    for cust in list_customers():
        cid = cust["id"]
        if cust["status"] != "active":
            continue
        cfg = get_customer_integrations(cid)
        if not cfg.get("seo_live"):
            continue
        if "seo" in (cfg.get("paused_channels") or []):
            continue

        try:
            res = run_agent_workflow(
                target_agent="seo_visibility",
                customer_id=cid,
                task_type="weekly_digest",
                scheduled=True,
            )
            if res.get("digest_markdown"):
                asyncio.run(tg.send_digest(res["digest_markdown"], customer_name=cust["name"]))
            results.append({"customer_id": cid, "customer_name": cust["name"], "status": res["status"]})
        except Exception as exc:
            logger.exception("Scheduled weekly digest failed for customer %s (%s): %s", cid, cust["name"], exc)
            results.append({"customer_id": cid, "customer_name": cust["name"], "status": "failed", "error": str(exc)})

    return results


def _get_customer_schedule_info(customer_id: int) -> dict[str, Any]:
    """Return last_run and next_scheduled_run metadata scoped to one customer."""
    cust = get_customer(customer_id)
    cfg = get_customer_integrations(customer_id) if cust else {}
    latest_run = get_latest_run(customer_id)

    next_run_iso: str | None = None
    schedule_status = "disabled"
    if cust and cust["status"] == "paused":
        schedule_status = "customer_paused"
    elif cfg.get("seo_live"):
        schedule_status = "scheduled"
        if _scheduler and _scheduler.running:
            job = _scheduler.get_job("weekly_seo_digest")
            if job and job.next_run_time:
                next_run_iso = job.next_run_time.isoformat()

    return {
        "schedule_status": schedule_status,
        "cron": get_settings().weekly_digest_cron,
        "next_run_at": next_run_iso,
        "last_run": latest_run,
    }


async def _maybe_start_telegram_poller() -> None:
    """Start Telegram polling if a valid token + polling mode are configured (DB overrides .env)."""
    global _telegram_poller
    settings = get_settings()
    try:
        from core.agency_config import get_agency_config
        use_polling_str = get_agency_config("telegram_use_polling") or str(settings.telegram_use_polling)
    except Exception:
        use_polling_str = str(settings.telegram_use_polling)
    use_polling = use_polling_str.lower() in ("true", "1", "yes")

    if not use_polling:
        return

    poller = TelegramApprovalConnector()
    if not poller.has_valid_bot_token():
        logger.warning("Telegram polling enabled but bot token not set; skipping.")
        return
    try:
        await poller.start_polling()
        _telegram_poller = poller
        logger.info("Telegram polling started (chat_id=%s).", poller.chat_id)
    except Exception as exc:
        logger.warning("Failed to start Telegram polling: %s", exc)


async def _restart_telegram_poller() -> dict[str, Any]:
    """Stop any running poller and start a fresh one — called after admin saves Telegram config."""
    global _telegram_poller
    if _telegram_poller is not None:
        try:
            await _telegram_poller.stop_polling()
        except Exception:
            pass
        _telegram_poller = None
    await _maybe_start_telegram_poller()
    return {
        "polling_active": _telegram_poller is not None,
        "chat_id": _telegram_poller.chat_id if _telegram_poller else None,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler, _telegram_poller
    init_db()
    settings = get_settings()
    app.title = settings.app_name
    if settings.app_env != "test":
        _scheduler = BackgroundScheduler()
        try:
            _scheduler.add_job(
                run_scheduled_weekly_digests_for_all_customers,
                CronTrigger.from_crontab(settings.weekly_digest_cron),
                id="weekly_seo_digest",
                replace_existing=True,
            )
            _scheduler.add_job(
                run_onpage_outcome_tracking,
                CronTrigger.from_crontab("0 7 * * *"),
                id="onpage_outcome_tracking",
                replace_existing=True,
            )
            _scheduler.add_job(
                _run_daily_kpi_snapshots,
                CronTrigger.from_crontab("0 6 * * *"),
                id="daily_kpi_snapshots",
                replace_existing=True,
            )
            _scheduler.add_job(
                _run_daily_alert_checks,
                CronTrigger.from_crontab("15 6 * * *"),  # 06:15 UTC — after snapshots
                id="daily_alert_checks",
                replace_existing=True,
            )
            _scheduler.add_job(
                _run_scheduled_client_reports,
                CronTrigger.from_crontab("0 8 * * *"),  # 08:00 UTC; weekly=Mondays, monthly=1st
                id="scheduled_client_reports",
                replace_existing=True,
            )
            from agents.review_reply_agent import run_review_reply_check_for_all_customers
            _scheduler.add_job(
                run_review_reply_check_for_all_customers,
                CronTrigger.from_crontab("0 10,18 * * *"),  # twice daily
                id="review_reply_check",
                replace_existing=True,
            )
            from core.account_manager import run_scheduled as run_account_manager
            _scheduler.add_job(
                run_account_manager,
                CronTrigger.from_crontab(settings.agent_cron, timezone="UTC"),
                id="account_manager",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            _scheduler.start()
            logger.info(
                "APScheduler started (weekly digest cron: %s, daily outcome check: 0 7 * * *).",
                settings.weekly_digest_cron,
            )
        except Exception as exc:
            logger.warning("Failed to start scheduler: %s", exc)

        await _maybe_start_telegram_poller()

    yield

    if _telegram_poller is not None:
        await _telegram_poller.stop_polling()
        _telegram_poller = None

    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)


app = FastAPI(
    title=get_settings().app_name,
    description=(
        "Multi-tenant agentic marketing automation platform: Phase 1 (SEO & Visibility + shared Telegram approvals) "
        "live per customer, Phases 2/3/5 wired as demo skeletons."
    ),
    version="0.3.0",
    lifespan=lifespan,
)

_PUBLIC_PATHS = {"/login", "/auth/login", "/auth/logout", "/webhooks/telegram", "/health", "/reports/shared", "/auth/google/callback",
                "/portal/login", "/portal/auth/login", "/portal/auth/logout"}
_HTML_ROUTES = {"/", "/settings", "/history", "/reports", "/reports/client", "/admin", "/insights", "/ads", "/content"}


def _extract_session_user(request: Request) -> str | None:
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    auth_header = request.headers.get("authorization", "")
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
    payload = verify_session_token(cookie_token or bearer_token)
    return str(payload["sub"]) if payload and "sub" in payload else None


app.include_router(features_router)
app.include_router(growth_router)


@app.middleware("http")
async def agency_auth_middleware(request: Request, call_next):
    """Protect dashboard, settings, history, and all customer/agent/proposal API routes (F027)."""
    settings = get_settings()
    if not settings.auth_enabled:
        return await call_next(request)

    path = request.url.path
    if path in _PUBLIC_PATHS or path.startswith("/portal/"):
        return await call_next(request)

    user = _extract_session_user(request)
    if user:
        request.state.agency_user = user
        return await call_next(request)

    accept = request.headers.get("accept", "")
    if path in _HTML_ROUTES or ("text/html" in accept and not path.startswith(("/customers", "/agents", "/proposals", "/audit-logs"))):
        next_target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(url=f"/login?next={quote(next_target, safe='/?=&')}", status_code=302)

    return JSONResponse(status_code=401, content={"detail": "Authentication required."})


# ----------------------------------------------------------------------
# Request Schemas
# ----------------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str
    password: str


class CustomerCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    website_url: str = Field("", max_length=512)
    industry: str | None = Field(default=None, max_length=255)
    contact_email: str | None = Field(default=None, max_length=255)
    contact_name: str | None = Field(default=None, max_length=255)


class CustomerUpdateRequest(BaseModel):
    name: str | None = None
    website_url: str | None = None
    industry: str | None = None
    status: Literal["active", "paused"] | None = None
    contact_email: str | None = None
    contact_name: str | None = None


class CustomerSettingsUpdateRequest(BaseModel):
    name: str | None = None
    website_url: str | None = None
    industry: str | None = None
    status: Literal["active", "paused"] | None = None
    contact_email: str | None = None
    contact_name: str | None = None
    alert_health_min: int | None = None
    alert_reputation_min: float | None = None
    alert_seo_drop: int | None = None
    alert_pending_max: int | None = None
    portal_can_approve: bool | None = None
    report_schedule: Literal["off", "weekly", "monthly"] | None = None

    seo_live: bool | None = None
    google_ads_live: bool | None = None
    meta_ads_live: bool | None = None
    content_live: bool | None = None
    seo_provider_enabled: bool | None = None
    wordpress_enabled: bool | None = None
    geo_live: bool | None = None
    paused_channels: list[str] | None = None

    gsc_site_url: str | None = None
    ga4_property_id: str | None = None
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None

    pagespeed_api_key: str | None = None

    seo_provider: Literal["semrush", "ahrefs"] | None = None
    semrush_api_key: str | None = None
    ahrefs_api_key: str | None = None
    seo_competitor_domains: str | None = None

    wordpress_base_url: str | None = None
    wordpress_username: str | None = None
    wordpress_app_password: str | None = None

    gbp_account_id: str | None = None
    gbp_location_id: str | None = None
    gbp_refresh_token: str | None = None

    trustpilot_api_key: str | None = None
    trustpilot_api_secret: str | None = None
    trustpilot_business_unit_id: str | None = None

    geo_provider_api_key: str | None = None
    google_ads_customer_id: str | None = None
    meta_ad_account_id: str | None = None
    target_cpa: float | None = None
    target_roas: float | None = None

    hubspot_api_key: str | None = None


class AgentRunRequest(BaseModel):
    customer_id: int = 1
    client_id: str | None = None
    task_type: str = "full_run"
    params: dict[str, Any] = Field(default_factory=dict)
    send_digest_to_telegram: bool = False


class DecisionRequest(BaseModel):
    decision: Literal["approve", "reject", "edit"]
    actor: str = "account_manager"
    notes: str | None = None
    edited_after_state: dict[str, Any] | None = None


class ClientWorkspaceCreate(BaseModel):
    id: str
    customer_id: int = 1
    name: str
    site_url: str = ""
    ga4_property_id: str = ""
    gbp_location_id: str = ""
    trustpilot_business_unit_id: str = ""
    target_cpa: float | None = None
    target_roas: float | None = None


class KillSwitchRequest(BaseModel):
    is_paused: bool
    paused_channels: list[str] = Field(default_factory=list)


class ReportShareRequest(BaseModel):
    start_date: str | None = None
    end_date: str | None = None


class ReportEmailRequest(BaseModel):
    to_email: str
    start_date: str | None = None
    end_date: str | None = None


# ----------------------------------------------------------------------
# Agency Authentication & Web Pages (F027)
# ----------------------------------------------------------------------
_API_DIR = Path(__file__).resolve().parent


def _render_html_page(filename: str) -> HTMLResponse:
    app_name = html.escape(get_settings().app_name)
    content = (_API_DIR / filename).read_text(encoding="utf-8")
    return HTMLResponse(content=content.replace("{{APP_NAME}}", app_name))


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page() -> HTMLResponse:
    """Serve the shared agency login page."""
    return _render_html_page("login.html")


@app.post("/auth/login")
def login(body: LoginRequest) -> JSONResponse:
    """Verify agency username/password and issue signed HttpOnly session cookie + bearer token."""
    if not verify_agency_credentials(body.username, body.password):
        raise HTTPException(status_code=401, detail="Invalid agency username or password.")

    token = create_session_token(body.username.strip())
    response = JSONResponse(
        content={
            "authenticated": True,
            "username": body.username.strip(),
            "token_type": "bearer",
            "access_token": token,
        }
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=get_settings().auth_session_ttl_hours * 3600,
    )
    return response


@app.post("/auth/logout")
def logout_post() -> JSONResponse:
    response = JSONResponse(content={"authenticated": False})
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


@app.get("/auth/logout", include_in_schema=False)
def logout_get() -> RedirectResponse:
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


# ── Google OAuth helpers ──────────────────────────────────────────────────────

_GOOGLE_SCOPES = " ".join([
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/analytics.readonly",
])

def _make_google_state(customer_id: int, purpose: str = "") -> str:
    ts = str(int(time.time()))
    msg = f"{purpose}{customer_id}:{ts}"
    secret = (get_settings().auth_secret_key or "marketing-automation-state").encode()
    sig = hmac.new(secret, msg.encode(), hashlib.sha256).hexdigest()[:20]
    return base64.urlsafe_b64encode(f"{msg}:{sig}".encode()).decode()

def _verify_google_state(state: str) -> tuple[str, int] | None:
    """('' for Search Console or 'ads', customer id), or None for a forged or old state."""
    try:
        decoded = base64.urlsafe_b64decode(state.encode()).decode()
        customer_id_str, ts_str, sig = decoded.rsplit(":", 2)
        msg = f"{customer_id_str}:{ts_str}"
        secret = (get_settings().auth_secret_key or "marketing-automation-state").encode()
        expected = hmac.new(secret, msg.encode(), hashlib.sha256).hexdigest()[:20]
        if not hmac.compare_digest(sig, expected):
            return None
        if abs(int(time.time()) - int(ts_str)) > 600:  # 10-minute window
            return None
        purpose = "ads" if customer_id_str.startswith("ads") else ""
        return purpose, int(customer_id_str.removeprefix("ads"))
    except Exception:
        return None


def _google_redirect_uri(request: Request) -> str:
    """Google accepts only https outside this computer. Behind a proxy the app sees plain http."""
    base = str(request.base_url).rstrip("/")
    if request.url.hostname not in ("localhost", "127.0.0.1", "testserver"):
        base = "https://" + base.split("://", 1)[1]
    return base + "/auth/google/callback"


def _google_consent(client_id: str, redirect_uri: str, scope: str, state: str) -> RedirectResponse:
    return RedirectResponse("https://accounts.google.com/o/oauth2/auth?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": scope,
        "state": state, "access_type": "offline", "prompt": "consent",
    }), status_code=302)


@app.get("/auth/google-ads/connect", include_in_schema=False)
def google_ads_connect(customer_id: int, request: Request) -> RedirectResponse:
    """One sign-in for the agency; each client then picks its own ad account on the Ads page."""
    from core.agency_config import get_agency_config

    client_id = get_agency_config("google_oauth_client_id")
    if not client_id or not get_agency_config("google_oauth_client_secret"):
        return RedirectResponse(f"/ads?customer_id={customer_id}&google_ads=no_app", status_code=302)
    return _google_consent(client_id, _google_redirect_uri(request), google_ads_sync.SCOPE,
                           _make_google_state(customer_id, "ads"))


def _finish_google_ads(request: Request, customer_id: int, code: str | None, error: str | None) -> RedirectResponse:
    from core.agency_config import get_agency_config

    def back(outcome: str) -> RedirectResponse:
        return RedirectResponse(f"/ads?customer_id={customer_id}&google_ads={outcome}", status_code=302)

    # The signed state could only come from the protected connect route; the session is checked as well.
    if get_settings().auth_enabled and not _extract_session_user(request):
        return RedirectResponse("/login?next=/ads", status_code=302)
    if error or not code:
        return back("cancelled")
    import requests as http_requests

    try:
        tokens = http_requests.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": get_agency_config("google_oauth_client_id"),
            "client_secret": get_agency_config("google_oauth_client_secret"),
            "redirect_uri": _google_redirect_uri(request), "grant_type": "authorization_code",
        }, timeout=10).json()
    except Exception as exc:
        logger.warning("Google Ads token exchange failed: %s", exc)
        return back("failed")
    if tokens.get("scope") and google_ads_sync.SCOPE not in tokens["scope"].split():
        return back("no_permission")
    if not tokens.get("refresh_token"):
        return back("failed")
    google_ads_sync.save_connection(tokens["refresh_token"])
    log_event(event_type="google_ads_connected", customer_id=customer_id, client_id=f"customer-{customer_id}",
              agent_name="system", actor="agency_admin", summary="Google Ads connected for the agency.", details={})
    return back("connected")


@app.get("/auth/google/connect", include_in_schema=False)
def google_oauth_connect(customer_id: int, request: Request) -> RedirectResponse:
    """Redirect to Google consent screen to obtain GSC/GA4 refresh token for a customer."""
    from core.agency_config import get_agency_config
    client_id = get_agency_config("google_oauth_client_id")
    if not client_id:
        return RedirectResponse(
            f"/settings?customer_id={customer_id}&google_error=no_client_id",
            status_code=302,
        )
    return _google_consent(client_id, _google_redirect_uri(request), _GOOGLE_SCOPES, _make_google_state(customer_id))


@app.get("/auth/google/callback", include_in_schema=False)
def google_oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Receive Google OAuth code, exchange for refresh token, store against customer."""
    import requests as http_requests
    from core.agency_config import get_agency_config
    from core.customers import update_customer_integrations

    verified = _verify_google_state(state) if state else None
    if verified and verified[0] == "ads":
        return _finish_google_ads(request, verified[1], code, error)
    if error or not code or not state:
        return RedirectResponse(f"/settings?google_error={quote(error or 'cancelled')}", status_code=302)
    if verified is None:
        return RedirectResponse("/settings?google_error=invalid_state", status_code=302)
    customer_id = verified[1]

    client_id = get_agency_config("google_oauth_client_id")
    client_secret = get_agency_config("google_oauth_client_secret")
    redirect_uri = _google_redirect_uri(request)

    try:
        resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        tokens = resp.json()
    except Exception as exc:
        logger.warning("Google token exchange failed: %s", exc)
        return RedirectResponse(
            f"/settings?customer_id={customer_id}&google_error=token_exchange_failed",
            status_code=302,
        )

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        return RedirectResponse(
            f"/settings?customer_id={customer_id}&google_error=no_refresh_token",
            status_code=302,
        )

    # A refresh token only works with the OAuth app that issued it, so store all three together.
    update_customer_integrations(customer_id, {
        "google_client_id": client_id,
        "google_client_secret": client_secret,
        "google_refresh_token": refresh_token,
    })
    log_event(
        event_type="google_oauth_connected",
        customer_id=customer_id,
        client_id=f"customer-{customer_id}",
        agent_name="system",
        actor="agency_admin",
        summary=f"Google Search Console / GA4 connected via OAuth for customer {customer_id}.",
        details={},
    )
    return RedirectResponse(
        f"/settings?customer_id={customer_id}&google_connected=1",
        status_code=302,
    )


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> HTMLResponse:
    """Serve the multi-tenant agency control center dashboard."""
    return _render_html_page("dashboard.html")


@app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
def settings_page() -> HTMLResponse:
    """Serve the per-customer credentials & feature-flags settings page."""
    return _render_html_page("settings.html")


@app.get("/history", response_class=HTMLResponse, include_in_schema=False)
def history_page() -> HTMLResponse:
    """Serve the full filterable Audit Log & Proposal History page."""
    return _render_html_page("history.html")


@app.get("/reports", response_class=HTMLResponse, include_in_schema=False)
def reports_builder_page() -> HTMLResponse:
    """Serve the agency's client weekly report builder page."""
    return _render_html_page("reports.html")


def _render_white_label_report_html(report_data: dict[str, Any]) -> HTMLResponse:
    cust_name = html.escape(report_data["customer"]["name"])
    raw_html = (_API_DIR / "client_report.html").read_text(encoding="utf-8")
    # Escape </script> defensively when embedding JSON inside <script type="application/json">
    safe_json = json.dumps(report_data).replace("</", "<\\/")
    rendered = raw_html.replace("{{CUSTOMER_NAME}}", cust_name).replace("{{REPORT_JSON}}", safe_json)
    return HTMLResponse(content=rendered)


@app.get("/reports/client", response_class=HTMLResponse, include_in_schema=False)
def client_report_html(
    customer_id: int = Query(1, ge=1),
    start_date: str | None = None,
    end_date: str | None = None,
) -> HTMLResponse:
    """Serve the standalone white-label HTML weekly report branded strictly with the customer's name."""
    try:
        report_data = build_customer_weekly_report(
            customer_id=customer_id,
            start_date=start_date,
            end_date=end_date,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _render_white_label_report_html(report_data)


@app.get("/reports/shared", response_class=HTMLResponse, include_in_schema=False)
def shared_client_report_html(token: str = Query(...)) -> HTMLResponse:
    """Serve a signed, read-only white-label client report link without requiring agency login."""
    payload = verify_report_share_token(token)
    if payload is None:
        raise HTTPException(status_code=403, detail="Invalid or expired report share link.")
    try:
        report_data = build_customer_weekly_report(
            customer_id=int(payload["cid"]),
            start_date=payload.get("sd"),
            end_date=payload.get("ed"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _render_white_label_report_html(report_data)


# ----------------------------------------------------------------------
# Admin Console — Agency-wide Configuration
# ----------------------------------------------------------------------
@app.get("/insights", response_class=HTMLResponse, include_in_schema=False)
def insights_page() -> HTMLResponse:
    """Serve the SEO Insights + Reputation hub page."""
    return _render_html_page("insights.html")


@app.get("/overview", response_class=HTMLResponse, include_in_schema=False)
def overview_page() -> HTMLResponse:
    """Serve the agency overview page."""
    return _render_html_page("overview.html")


@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
def admin_page() -> HTMLResponse:
    """Serve the agency admin console."""
    return _render_html_page("admin.html")


@app.get("/admin/settings")
def get_admin_settings() -> dict[str, Any]:
    """Return all agency config values (secrets masked)."""
    from core.agency_config import get_all_agency_config
    from core.llm import llm_status
    cfg = get_all_agency_config()
    cfg["_llm_status"] = llm_status()
    return cfg


class AdminSettingsRequest(BaseModel):
    llm_provider: str | None = None
    llm_model: str | None = None
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    google_api_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_use_polling: str | None = None
    telegram_webhook_url: str | None = None
    smtp_host: str | None = None
    smtp_port: str | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str | None = None
    semrush_api_key: str | None = None
    ahrefs_api_key: str | None = None
    seo_provider: str | None = None
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: str | None = None
    app_name: str | None = None
    agency_name: str | None = None
    app_base_url: str | None = None


@app.put("/admin/settings")
async def save_admin_settings(body: AdminSettingsRequest) -> dict[str, Any]:
    """Persist agency config to DB (secrets Fernet-encrypted). Restarts Telegram poller if token/mode changed."""
    from core.agency_config import save_agency_config_bulk
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    save_agency_config_bulk(payload)

    telegram_changed = any(k in payload for k in ("telegram_bot_token", "telegram_chat_id", "telegram_use_polling"))
    poller_status: dict[str, Any] = {}
    if telegram_changed:
        poller_status = await _restart_telegram_poller()

    return {"ok": True, "saved_keys": list(payload.keys()), "poller": poller_status}


@app.post("/admin/telegram/restart-poller")
async def restart_telegram_poller_endpoint() -> dict[str, Any]:
    """Manually restart the Telegram polling process — useful after updating the bot token."""
    return await _restart_telegram_poller()


@app.get("/admin/telegram/status")
def telegram_poller_status() -> dict[str, Any]:
    """Return current Telegram poller state."""
    active = _telegram_poller is not None and bool(getattr(_telegram_poller, "_polling_app", None))
    return {
        "polling_active": active,
        "chat_id": _telegram_poller.chat_id if _telegram_poller else None,
        "has_token": bool(_telegram_poller and _telegram_poller.has_valid_bot_token()) if _telegram_poller else False,
    }


@app.post("/admin/test/llm")
def test_llm_connection() -> dict[str, Any]:
    """Send a minimal ping to the configured LLM and return latency + model info."""
    from core.llm import get_chat_model, llm_status
    status = llm_status()
    if not status["configured"]:
        return {"ok": False, "error": "LLM not configured — add an API key in Admin → LLM Settings.", **status}
    try:
        from langchain_core.messages import HumanMessage
        import time
        model = get_chat_model()
        t0 = time.time()
        resp = model.invoke([HumanMessage(content="Reply with the single word: pong")])
        latency_ms = int((time.time() - t0) * 1000)
        from core.llm import clear_ai_error, response_text
        clear_ai_error()
        return {"ok": True, "response": response_text(resp.content)[:120], "latency_ms": latency_ms,
                **{**status, "last_error": None}}
    except Exception as exc:
        from core.llm import record_ai_error
        record_ai_error(exc)
        return {"ok": False, "error": str(exc), **status}


@app.post("/admin/test/telegram")
async def test_telegram_connection() -> dict[str, Any]:
    """Send a test message to the configured Telegram chat."""
    from core.agency_config import get_agency_config
    bot_token = get_agency_config("telegram_bot_token")
    chat_id   = get_agency_config("telegram_chat_id")
    if not bot_token or not chat_id:
        return {"ok": False, "error": "Telegram bot token or chat ID not configured."}
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": "✅ Marketing Automation test message — Telegram is connected!"},
            )
        data = r.json()
        if data.get("ok"):
            return {"ok": True, "message_id": data["result"]["message_id"]}
        return {"ok": False, "error": data.get("description", "Unknown Telegram error")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/admin/test/smtp")
def test_smtp_connection() -> dict[str, Any]:
    """Send a test email via the configured SMTP settings."""
    from core.agency_config import get_agency_config
    host     = get_agency_config("smtp_host")
    port     = int(get_agency_config("smtp_port") or "587")
    user     = get_agency_config("smtp_user")
    password = get_agency_config("smtp_password")
    from_email = get_agency_config("smtp_from_email") or user
    if not host or not user:
        return {"ok": False, "error": "SMTP host or username not configured."}
    try:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText("Marketing Automation SMTP test — connection verified.")
        msg["Subject"] = "SMTP Test — Marketing Automation"
        msg["From"] = from_email
        msg["To"] = from_email
        with smtplib.SMTP(host, port, timeout=10) as s:
            s.ehlo()
            s.starttls()
            if password:
                s.login(user, password)
            s.sendmail(from_email, [from_email], msg.as_string())
        return {"ok": True, "sent_to": from_email}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ----------------------------------------------------------------------
# Multi-Tenant Customers & Scoped Settings
# ----------------------------------------------------------------------
@app.get("/customers")
def get_all_customers() -> list[dict[str, Any]]:
    customers = list_customers()
    enriched: list[dict[str, Any]] = []
    for c in customers:
        sched = _get_customer_schedule_info(c["id"])
        cfg = get_customer_integrations(c["id"])
        enriched.append({**c, "phase_flags": cfg["phase_flags"], "schedule": sched})
    return enriched


@app.get("/agency/overview")
def agency_overview() -> dict[str, Any]:
    """Aggregate KPIs, health scores and pending actions for every customer."""
    from db.database import get_db
    from db.models import CustomerMetricsSnapshot, ReviewReplyProposal
    from datetime import date, timedelta

    customers = list_customers()
    rows = []

    with get_db() as db:
        for c in customers:
            cid = c["id"]

            # Latest KPI snapshot
            snap = (
                db.query(CustomerMetricsSnapshot)
                .filter(CustomerMetricsSnapshot.customer_id == cid)
                .order_by(CustomerMetricsSnapshot.snapshot_date.desc())
                .first()
            )
            prev_snap = None
            if snap:
                week_ago = snap.snapshot_date - timedelta(days=7)
                prev_snap = (
                    db.query(CustomerMetricsSnapshot)
                    .filter(
                        CustomerMetricsSnapshot.customer_id == cid,
                        CustomerMetricsSnapshot.snapshot_date <= week_ago,
                    )
                    .order_by(CustomerMetricsSnapshot.snapshot_date.desc())
                    .first()
                )

            # Pending proposals (workflow proposals)
            from db.models import ProposalRecord
            pending_proposals = (
                db.query(ProposalRecord)
                .filter(ProposalRecord.customer_id == cid, ProposalRecord.status == "pending")
                .count()
            )

            # Pending review replies
            pending_replies = (
                db.query(ReviewReplyProposal)
                .filter(
                    ReviewReplyProposal.customer_id == cid,
                    ReviewReplyProposal.status == "pending",
                )
                .count()
            )

            # Last run
            sched = _get_customer_schedule_info(cid)
            last_run = sched.get("last_run")

            # KPIs
            kpis: dict[str, Any] = {}
            if snap:
                def _delta(cur, prev_val):
                    if cur is None or prev_val is None:
                        return None
                    return round(cur - prev_val, 2)

                kpis = {
                    "seo_authority": snap.seo_authority,
                    "seo_authority_delta": _delta(snap.seo_authority, prev_snap.seo_authority if prev_snap else None),
                    "reputation_avg": float(snap.reputation_avg) if snap.reputation_avg else None,
                    "reputation_delta": _delta(
                        float(snap.reputation_avg) if snap.reputation_avg else None,
                        float(prev_snap.reputation_avg) if (prev_snap and prev_snap.reputation_avg) else None,
                    ),
                    "organic_keywords": snap.organic_keywords,
                    "keywords_delta": _delta(snap.organic_keywords, prev_snap.organic_keywords if prev_snap else None),
                    "hubspot_open_deals": snap.hubspot_open_deals,
                }

            # Health score (0-100): deductions for bad signals
            health = 100
            if c.get("status") == "paused":
                health -= 25
            if not last_run:
                health -= 20
            elif last_run.get("started_at"):
                from datetime import datetime, timezone
                try:
                    ts = datetime.fromisoformat(last_run["started_at"].replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - ts).days > 14:
                        health -= 15
                except Exception:
                    pass
            if pending_proposals > 5:
                health -= 15
            elif pending_proposals > 2:
                health -= 7
            rep = kpis.get("reputation_avg")
            if rep is not None and rep < 4.0:
                health -= 10
            auth_delta = kpis.get("seo_authority_delta")
            if auth_delta is not None and auth_delta < -5:
                health -= 10
            health = max(0, min(100, health))

            rows.append({
                "id": cid,
                "name": c["name"],
                "status": c.get("status", "active"),
                "website_url": c.get("website_url", ""),
                "industry": c.get("industry", ""),
                "health_score": health,
                "pending_proposals": pending_proposals,
                "pending_replies": pending_replies,
                "last_run": last_run,
                "kpis": kpis,
            })

    # Agency-level aggregates
    total_pending = sum(r["pending_proposals"] + r["pending_replies"] for r in rows)
    active_count = sum(1 for r in rows if r["status"] == "active")
    rep_scores = [r["kpis"]["reputation_avg"] for r in rows if r["kpis"].get("reputation_avg")]
    avg_rep = round(sum(rep_scores) / len(rep_scores), 2) if rep_scores else None
    total_deals = sum(r["kpis"].get("hubspot_open_deals") or 0 for r in rows)

    return {
        "customers": rows,
        "summary": {
            "total_customers": len(rows),
            "active_customers": active_count,
            "total_pending_actions": total_pending,
            "avg_reputation": avg_rep,
            "total_open_deals": total_deals,
        },
    }


@app.post("/customers")
def onboard_customer(body: CustomerCreateRequest) -> dict[str, Any]:
    cust = create_customer(name=body.name, website_url=body.website_url, industry=body.industry, contact_email=body.contact_email, contact_name=body.contact_name)
    log_event(
        event_type="customer_onboarded",
        customer_id=cust["id"],
        client_id=f"customer-{cust['id']}",
        agent_name="system",
        actor="agency_admin",
        summary=f"Onboarded new customer '{cust['name']}' ({cust['website_url']}).",
    )
    return {
        "customer": cust,
        "settings": get_customer_integrations(cust["id"]),
        "redirect_url": f"/settings?customer_id={cust['id']}",
    }


@app.get("/customers/{customer_id}")
def get_customer_detail(customer_id: int) -> dict[str, Any]:
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    cfg = get_customer_integrations(customer_id)
    return {
        **cust,
        "phase_flags": cfg["phase_flags"],
        "schedule": _get_customer_schedule_info(customer_id),
        "connectors": get_customer_connector_health(customer_id),
    }


@app.patch("/customers/{customer_id}")
def patch_customer(customer_id: int, body: CustomerUpdateRequest) -> dict[str, Any]:
    try:
        updated = update_customer(
            customer_id,
            name=body.name,
            website_url=body.website_url,
            industry=body.industry,
            status=body.status,
            contact_email=body.contact_email,
            contact_name=body.contact_name,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return updated


@app.get("/customers/{customer_id}/settings")
def get_customer_settings_endpoint(customer_id: int) -> dict[str, Any]:
    try:
        return get_customer_integrations(customer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.put("/customers/{customer_id}/settings")
def save_customer_settings_endpoint(customer_id: int, body: CustomerSettingsUpdateRequest) -> dict[str, Any]:
    try:
        updates = body.model_dump(exclude_unset=True)
        # Route contact + alert fields to the Customer table, not CustomerIntegration
        _customer_keys = ("name", "website_url", "industry", "status", "contact_email", "contact_name",
                          "alert_health_min", "alert_reputation_min", "alert_seo_drop", "alert_pending_max",
                          "portal_can_approve", "report_schedule")
        customer_fields = {k: updates.pop(k) for k in _customer_keys if k in updates}
        if customer_fields:
            update_customer(customer_id, **customer_fields)
        saved = update_customer_integrations(customer_id, updates)
        log_event(
            event_type="customer_settings_updated",
            customer_id=customer_id,
            client_id=f"customer-{customer_id}",
            agent_name="system",
            actor="agency_admin",
            summary=f"[{saved['customer_name']}] Updated customer integrations & feature flags.",
            details={"updated_fields": sorted({**customer_fields, **updates}.keys())},
        )
        return saved
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/customers/{customer_id}/settings/secret/{field_name}")
def delete_customer_secret_endpoint(customer_id: int, field_name: str) -> dict[str, Any]:
    try:
        return clear_customer_secret(customer_id, field_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/customers/{customer_id}/runs")
def get_customer_runs(customer_id: int, limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    return {
        "customer_id": customer_id,
        "schedule": _get_customer_schedule_info(customer_id),
        "runs": list_run_history(customer_id=customer_id, limit=limit),
    }


@app.get("/customers/{customer_id}/reputation")
def get_customer_reputation(customer_id: int) -> dict[str, Any]:
    """Return unified reputation data: Trustpilot + Google Business Profile reviews and scores."""
    from core.reputation import build_reputation_data

    try:
        return build_reputation_data(customer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _seo_connector_for(customer_id: int, cfg: dict[str, Any]):
    """SEO data connector with this customer's own decrypted keys, else the agency-wide key.

    `cfg` only carries a masked placeholder for secrets, so it must never be used as a key.
    """
    from connectors.seo_data_provider import SEODataProviderConnector

    own = build_customer_connectors(customer_id)["seo_provider"]
    return SEODataProviderConnector(
        semrush_api_key=own.semrush_api_key or None,
        ahrefs_api_key=own.ahrefs_api_key or None,
        provider=cfg.get("seo_provider") or None,
    )


@app.get("/customers/{customer_id}/seo-insights")
def get_customer_seo_insights(customer_id: int) -> dict[str, Any]:
    """Return SEMrush/Ahrefs domain overview + top keywords + keyword gaps for a customer."""
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")

    site_url = cust.get("website_url") or ""
    if not site_url:
        raise HTTPException(status_code=422, detail="Customer has no website_url configured.")

    cfg = get_customer_integrations(customer_id)
    competitors = [d.strip() for d in (cfg.get("seo_competitor_domains") or "").split(",") if d.strip()]

    seo = _seo_connector_for(customer_id, cfg)
    overview  = seo.fetch_domain_overview(site_url=site_url)
    full_data = seo.fetch_data(site_url=site_url, competitors=competitors or None, limit=30)
    return {
        "customer_id": customer_id,
        "customer_name": cust["name"],
        "site_url": site_url,
        "overview": overview,
        "top_keywords": full_data.get("own_keywords", [])[:20],
        "keyword_gaps": full_data.get("keyword_gaps", [])[:15],
        "backlinks": full_data.get("backlinks", {}),
        "provider": seo.provider,
        "available": full_data.get("available", False),
        "reason": full_data.get("reason"),
    }


@app.get("/customers/{customer_id}/hubspot")
def get_customer_hubspot_snapshot(customer_id: int) -> dict[str, Any]:
    """Return HubSpot CRM snapshot: open deals, pipeline value, contact count."""
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    hs = build_customer_connectors(customer_id)["hubspot"]
    return {"customer_id": customer_id, "customer_name": cust["name"], **hs.get_snapshot()}


@app.get("/customers/{customer_id}/kpis")
def get_customer_kpis(customer_id: int) -> dict[str, Any]:
    """Return current KPIs with week-on-week deltas from stored snapshots."""
    from datetime import date, timedelta
    from db.database import get_db
    from db.models import CustomerMetricsSnapshot

    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")

    with get_db() as db:
        today = date.today()
        week_ago = today - timedelta(days=7)
        snapshots = (
            db.query(CustomerMetricsSnapshot)
            .filter(CustomerMetricsSnapshot.customer_id == customer_id)
            .order_by(CustomerMetricsSnapshot.snapshot_date.desc())
            .limit(14)
            .all()
        )

    latest = snapshots[0] if snapshots else None
    # Find the snapshot closest to 7 days ago
    prev = None
    for s in snapshots[1:]:
        if s.snapshot_date <= week_ago:
            prev = s
            break

    def delta(curr, prev_val):
        if curr is None or prev_val is None:
            return None
        return round(curr - prev_val, 2)

    def pct(curr, prev_val):
        if curr is None or prev_val is None or prev_val == 0:
            return None
        return round((curr - prev_val) / prev_val * 100, 1)

    return {
        "customer_id": customer_id,
        "snapshot_date": latest.snapshot_date.isoformat() if latest else None,
        "seo_authority":    {"value": latest.seo_authority    if latest else None, "delta": delta(latest.seo_authority    if latest else None, prev.seo_authority    if prev else None)},
        "reputation_avg":   {"value": latest.reputation_avg   if latest else None, "delta": delta(latest.reputation_avg   if latest else None, prev.reputation_avg   if prev else None)},
        "organic_keywords": {"value": latest.organic_keywords if latest else None, "delta": delta(latest.organic_keywords if latest else None, prev.organic_keywords if prev else None), "pct": pct(latest.organic_keywords if latest else None, prev.organic_keywords if prev else None)},
        "organic_traffic":  {"value": latest.organic_traffic  if latest else None, "delta": delta(latest.organic_traffic  if latest else None, prev.organic_traffic  if prev else None), "pct": pct(latest.organic_traffic  if latest else None, prev.organic_traffic  if prev else None)},
        "review_count":     {"value": latest.review_count     if latest else None, "delta": delta(latest.review_count     if latest else None, prev.review_count     if prev else None)},
        "hubspot_open_deals": {"value": latest.hubspot_open_deals if latest else None, "delta": delta(latest.hubspot_open_deals if latest else None, prev.hubspot_open_deals if prev else None)},
        "has_data": latest is not None,
    }


@app.post("/customers/{customer_id}/kpis/snapshot")
def trigger_kpi_snapshot(customer_id: int) -> dict[str, Any]:
    """Manually trigger a KPI snapshot for a customer (also runs on schedule)."""
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    count = _record_kpi_snapshot(customer_id)
    return {"ok": True, "metrics_recorded": count}


def _record_kpi_snapshot(customer_id: int) -> int:
    """Record today's KPI snapshot for a customer. Returns 1 on success, 0 on skip/error."""
    from datetime import date
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from db.database import get_db
    from db.models import CustomerMetricsSnapshot
    try:
        cfg = get_customer_integrations(customer_id)
        site_url = get_customer(customer_id).get("website_url") or ""

        # SEO snapshot
        seo_authority = None
        organic_keywords = None
        organic_traffic = None
        try:
            seo = _seo_connector_for(customer_id, cfg)
            if seo.enabled and site_url:
                ov = seo.fetch_domain_overview(site_url=site_url)
                seo_authority = ov.get("authority_score") or ov.get("domain_rating")
                organic_keywords = ov.get("organic_keywords")
                organic_traffic = ov.get("organic_traffic")
        except Exception:
            pass

        # Reputation snapshot
        reputation_avg = None
        review_count = None
        try:
            tp = build_customer_connectors(customer_id)["trustpilot"]
            if tp.is_configured():
                tp_data = tp.fetch_data()
                reviews = tp_data.get("reviews", [])
                scores = [r["rating"] for r in reviews if r.get("rating")]
                if scores:
                    reputation_avg = round(sum(scores) / len(scores), 2)
                    review_count = len(scores)
        except Exception:
            pass

        # HubSpot snapshot
        hubspot_open_deals = None
        try:
            hs = build_customer_connectors(customer_id)["hubspot"]
            if hs.enabled:
                snap = hs.get_deals_summary()
                hubspot_open_deals = snap.get("open_deal_count")
        except Exception:
            pass

        with get_db() as db:
            today = date.today()
            existing = db.query(CustomerMetricsSnapshot).filter_by(
                customer_id=customer_id, snapshot_date=today
            ).first()
            if existing:
                existing.seo_authority = seo_authority if seo_authority is not None else existing.seo_authority
                existing.reputation_avg = reputation_avg if reputation_avg is not None else existing.reputation_avg
                existing.organic_keywords = organic_keywords if organic_keywords is not None else existing.organic_keywords
                existing.organic_traffic = organic_traffic if organic_traffic is not None else existing.organic_traffic
                existing.review_count = review_count if review_count is not None else existing.review_count
                existing.hubspot_open_deals = hubspot_open_deals if hubspot_open_deals is not None else existing.hubspot_open_deals
            else:
                db.add(CustomerMetricsSnapshot(
                    customer_id=customer_id,
                    snapshot_date=today,
                    seo_authority=seo_authority,
                    reputation_avg=reputation_avg,
                    organic_keywords=organic_keywords,
                    organic_traffic=organic_traffic,
                    review_count=review_count,
                    hubspot_open_deals=hubspot_open_deals,
                ))
            db.commit()
        return 1
    except Exception as exc:
        logger.warning("KPI snapshot failed for customer %d: %s", customer_id, exc)
        return 0


def _run_daily_kpi_snapshots() -> None:
    """Scheduled: record KPI snapshots for all active customers."""
    for c in list_customers():
        if c.get("status") == "active":
            _record_kpi_snapshot(c["id"])


def _run_daily_alert_checks() -> None:
    """Scheduled: check KPI alert thresholds for all active customers (runs after kpi snapshots)."""
    from core.alerts import run_alert_check_for_all_customers
    from db.database import get_db
    with get_db() as db:
        run_alert_check_for_all_customers(db)


def _check_customer_exists(customer_id: int) -> None:
    if get_customer(customer_id) is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")


def _run_scheduled_client_reports() -> None:
    """Scheduled: email each customer's weekly/monthly report when due."""
    from core.report_schedule import run_scheduled_reports
    run_scheduled_reports()


class ReportSendNowRequest(BaseModel):
    kind: Literal["weekly", "monthly"] = "weekly"
    to_email: str | None = None


@app.post("/customers/{customer_id}/report/send-scheduled-now")
def send_scheduled_report_now(customer_id: int, body: ReportSendNowRequest) -> dict[str, Any]:
    """Agency admin: send the scheduled-style report email right now (does not affect the schedule)."""
    _check_customer_exists(customer_id)
    from core.report_schedule import send_client_report
    result = send_client_report(customer_id, body.kind, to_email=body.to_email, mark_sent=False)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/customers/{customer_id}/alerts/check")
def trigger_alert_check(customer_id: int) -> dict[str, Any]:
    """Manually trigger KPI alert check for one customer (useful for testing thresholds)."""
    _check_customer_exists(customer_id)
    from core.alerts import check_and_send_alerts
    from db.database import get_db
    with get_db() as db:
        return check_and_send_alerts(customer_id, db)


@app.get("/customers/{customer_id}/review-replies")
def list_review_reply_proposals(customer_id: int) -> list[dict[str, Any]]:
    """Return pending and recent review reply proposals for a customer."""
    from db.database import get_db
    from db.models import ReviewReplyProposal
    with get_db() as db:
        rows = (
            db.query(ReviewReplyProposal)
            .filter(ReviewReplyProposal.customer_id == customer_id)
            .order_by(ReviewReplyProposal.created_at.desc())
            .limit(20)
            .all()
        )
    return [
        {
            "id": r.id,
            "platform": r.platform,
            "review_id": r.review_id,
            "review_author": r.review_author,
            "review_rating": r.review_rating,
            "review_text": (r.review_text or "")[:200],
            "draft_reply": r.draft_reply,
            "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@app.post("/customers/{customer_id}/review-replies/scan")
async def trigger_review_reply_scan(customer_id: int) -> dict[str, Any]:
    """Manually trigger a review-reply scan for one customer (non-blocking)."""
    from agents.review_reply_agent import process_customer_reviews
    from db.database import get_db
    from db.models import Customer
    with get_db() as db:
        cust = db.query(Customer).filter(Customer.id == customer_id).first()
        if not cust:
            raise HTTPException(status_code=404, detail="Customer not found")
        name = cust.name
    import asyncio
    asyncio.create_task(asyncio.to_thread(process_customer_reviews, customer_id, name))
    return {"queued": True, "customer_id": customer_id}


@app.get("/customers/{customer_id}/report")
def get_customer_report_json(
    customer_id: int,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    try:
        return build_customer_weekly_report(
            customer_id=customer_id,
            start_date=start_date,
            end_date=end_date,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/customers/{customer_id}/report/share-link")
def create_customer_report_share_link(customer_id: int, body: ReportShareRequest) -> dict[str, Any]:
    try:
        report = build_customer_weekly_report(
            customer_id=customer_id,
            start_date=body.start_date,
            end_date=body.end_date,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    token = create_report_share_token(
        customer_id=customer_id,
        start_date=report["period"]["start_date"],
        end_date=report["period"]["end_date"],
        ttl_days=7,
    )
    return {
        "customer_id": customer_id,
        "token": token,
        "share_url": f"/reports/shared?token={token}",
        "expires_in_days": 7,
    }


@app.post("/customers/{customer_id}/report/send-email")
def email_customer_report(customer_id: int, body: ReportEmailRequest) -> dict[str, Any]:
    try:
        report = build_customer_weekly_report(
            customer_id=customer_id,
            start_date=body.start_date,
            end_date=body.end_date,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    html_resp = _render_white_label_report_html(report)
    html_str = html_resp.body.decode("utf-8") if isinstance(html_resp.body, bytes) else str(html_resp.body)
    cust_name = report["customer"]["name"]
    subject = f"{cust_name} — Weekly Marketing Report ({report['period']['start_date']} to {report['period']['end_date']})"
    res = send_report_email(
        to_email=body.to_email,
        customer_name=cust_name,
        subject=subject,
        html_body=html_str,
    )
    if not res.get("sent"):
        raise HTTPException(status_code=400, detail=res.get("reason", "Email delivery unavailable."))
    return res


# ----------------------------------------------------------------------
# Health & Roadmap Status (Scoped to Customer)
# ----------------------------------------------------------------------
@app.get("/health")
def health(request: Request, customer_id: int = Query(1, ge=1)) -> dict[str, Any]:
    settings = get_settings()
    db_ok = check_db_health()
    db_type = "sqlite" if "sqlite" in (settings.database_url or "") else "postgresql"
    customer_count = len(list_customers())
    checkpointer = "MemorySaver" if "sqlite" in (settings.database_url or "") else "PostgresSaver"

    if settings.auth_enabled and not _extract_session_user(request):
        return {
            "status": "ok",
            "app_name": settings.app_name,
            "db_healthy": db_ok,
            "database_healthy": db_ok,
            "db_type": db_type,
            "auth_required": True,
        }

    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    cfg = get_customer_integrations(customer_id)
    return {
        "status": "ok",
        "app_name": settings.app_name,
        "db_healthy": db_ok,
        "database_healthy": db_ok,
        "db_type": db_type,
        "langgraph_checkpointer": checkpointer,
        "scheduler_running": bool(_scheduler and _scheduler.running),
        "telegram_polling_active": bool(_telegram_poller and _telegram_poller._polling_app),
        "customer_count": customer_count,
        "customer": cust,
        "phase_flags": cfg["phase_flags"],
        "schedule": _get_customer_schedule_info(customer_id),
        "connectors": get_customer_connector_health(customer_id),
    }


@app.get("/roadmap")
def roadmap(customer_id: int = Query(1, ge=1)) -> dict[str, Any]:
    cust = get_customer(customer_id)
    if cust is None:
        raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
    cfg = get_customer_integrations(customer_id)
    return {
        "customer_id": customer_id,
        "customer_name": cust["name"],
        "phases": [
            {
                "phase": 1,
                "name": "SEO & Visibility + Telegram Approvals",
                "enabled": bool(cfg.get("seo_live")),
                "status": "ON" if cfg.get("seo_live") else "OFF (CONFIGURE IN SETTINGS)",
                "endpoint": "/agents/seo-visibility/run",
                "digest_endpoint": "/agents/seo-visibility/weekly-digest",
            },
            # No live code exists for these three yet, whatever an old saved flag says.
            {
                "phase": 2,
                "name": "Google Ads",
                "enabled": False,
                "status": "DEMO ONLY (NOT BUILT)",
                "endpoint": "/agents/google-ads/run",
            },
            {
                "phase": 3,
                "name": "Meta Ads",
                "enabled": False,
                "status": "DEMO ONLY (NOT BUILT)",
                "endpoint": "/agents/meta-ads/run",
            },
            {
                "phase": 5,
                "name": "Content & Email/CRM",
                "enabled": False,
                "status": "DEMO ONLY (NOT BUILT)",
                "endpoint": "/agents/content/run",
            },
        ],
    }


# ----------------------------------------------------------------------
# Legacy Client Workspaces & Kill Switch (Bridged to Customer)
# ----------------------------------------------------------------------
@app.post("/clients")
def create_or_update_client(body: ClientWorkspaceCreate) -> dict[str, Any]:
    with get_db() as db:
        existing = db.get(ClientWorkspace, body.id)
        if existing is None:
            existing = ClientWorkspace(**body.model_dump())
            db.add(existing)
        else:
            for k, v in body.model_dump().items():
                setattr(existing, k, v)
        db.flush()
    return {"status": "saved", "client_id": body.id, "customer_id": body.customer_id}


@app.get("/clients")
def list_clients() -> list[dict[str, Any]]:
    from sqlalchemy import select

    with get_db() as db:
        rows = db.scalars(select(ClientWorkspace)).all()
        return [
            {
                "id": r.id,
                "customer_id": r.customer_id,
                "name": r.name,
                "site_url": r.site_url,
                "is_paused": r.is_paused,
                "paused_channels": r.paused_channels or [],
                "target_cpa": r.target_cpa,
                "target_roas": r.target_roas,
            }
            for r in rows
        ]


@app.post("/clients/{client_id}/kill-switch")
def toggle_kill_switch(client_id: str, body: KillSwitchRequest, customer_id: int = Query(1, ge=1)) -> dict[str, Any]:
    with get_db() as db:
        client = db.get(ClientWorkspace, client_id)
        if client is None:
            client = ClientWorkspace(id=client_id, customer_id=customer_id, name=client_id)
            db.add(client)
        client.is_paused = body.is_paused
        client.paused_channels = body.paused_channels
    log_event(
        event_type="kill_switch_updated",
        customer_id=customer_id,
        client_id=client_id,
        agent_name="system",
        actor="admin",
        summary=f"Kill switch updated: is_paused={body.is_paused}, paused_channels={body.paused_channels}",
    )
    return {
        "customer_id": customer_id,
        "client_id": client_id,
        "is_paused": body.is_paused,
        "paused_channels": body.paused_channels,
    }


# ----------------------------------------------------------------------
# Agent Endpoints (Scoped to customer_id)
# ----------------------------------------------------------------------
@app.post("/agents/seo-visibility/run")
def run_seo_visibility(body: AgentRunRequest) -> dict[str, Any]:
    try:
        return run_agent_workflow(
            target_agent="seo_visibility",
            customer_id=body.customer_id,
            client_id=body.client_id,
            task_type=body.task_type,
            params=body.params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/agents/seo-visibility/weekly-digest")
async def run_seo_weekly_digest(body: AgentRunRequest) -> dict[str, Any]:
    try:
        result = run_agent_workflow(
            target_agent="seo_visibility",
            customer_id=body.customer_id,
            client_id=body.client_id,
            task_type="weekly_digest",
            params=body.params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if body.send_digest_to_telegram and result.get("digest_markdown"):
        tg = TelegramApprovalConnector()
        msg_ids = await tg.send_digest(result["digest_markdown"], customer_name=result.get("customer_name"))
        result["telegram_digest_message_ids"] = msg_ids
    return result


@app.post("/agents/google-ads/run")
def run_google_ads_skeleton(body: AgentRunRequest) -> dict[str, Any]:
    try:
        res = run_agent_workflow(
            target_agent="google_ads",
            customer_id=body.customer_id,
            client_id=body.client_id,
            task_type=body.task_type or "budget_review",
            params=body.params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    res["demo_banner"] = f"DEMO DATA — Phase 2 Google Ads Skeleton ({res['customer_name']})"
    return res


@app.post("/agents/meta-ads/run")
def run_meta_ads_skeleton(body: AgentRunRequest) -> dict[str, Any]:
    try:
        res = run_agent_workflow(
            target_agent="meta_ads",
            customer_id=body.customer_id,
            client_id=body.client_id,
            task_type=body.task_type or "campaign_review",
            params=body.params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    res["demo_banner"] = f"DEMO DATA — Phase 3 Meta Ads Skeleton ({res['customer_name']})"
    return res


@app.post("/agents/content/run")
def run_content_skeleton(body: AgentRunRequest) -> dict[str, Any]:
    try:
        res = run_agent_workflow(
            target_agent="content",
            customer_id=body.customer_id,
            client_id=body.client_id,
            task_type=body.task_type or "content_draft",
            params=body.params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    res["demo_banner"] = f"DEMO DATA — Phase 5 Content & Email Placeholder ({res['customer_name']})"
    return res


@app.post("/customers/{customer_id}/digest/send")
def send_customer_digest_email(customer_id: int, run_id: str | None = None) -> dict[str, Any]:
    """Send the latest (or a specific) digest run to the customer's contact_email via SMTP."""
    from connectors.email_sender import send_digest_email
    from core.reports import client_safe_digest
    from db.models import Customer
    from sqlalchemy import select
    with get_db() as db:
        customer = db.get(Customer, customer_id)
        if customer is None:
            raise HTTPException(status_code=404, detail="Customer not found")
        if not customer.contact_email:
            raise HTTPException(
                status_code=422,
                detail="No contact_email set for this customer. Add one in Settings first."
            )
        # Fetch the requested run or the most recent completed digest
        from db.models import RunHistoryRecord
        if run_id:
            record = db.get(RunHistoryRecord, run_id)
            if record is None or record.customer_id != customer_id:
                raise HTTPException(status_code=404, detail="Run not found")
            if record.mock:
                raise HTTPException(status_code=422, detail="This run holds demo data, so it cannot be sent to a client.")
        else:
            record = db.scalars(
                select(RunHistoryRecord)
                .where(
                    RunHistoryRecord.customer_id == customer_id,
                    RunHistoryRecord.digest_markdown != "",
                    RunHistoryRecord.mock.is_not(True),
                )
                .order_by(RunHistoryRecord.started_at.desc())
            ).first()
        if record is None or not record.digest_markdown:
            raise HTTPException(status_code=404, detail="No digest found for this customer")

        result = send_digest_email(
            to_email=customer.contact_email,
            to_name=customer.contact_name or "",
            customer_name=customer.name,
            digest_markdown=client_safe_digest(record.digest_markdown),
        )
    if result["ok"]:
        return {
            "sent": True,
            "to": customer.contact_email,
            "run_id": record.id,
            "run_date": record.started_at.isoformat() if record.started_at else None,
        }
    raise HTTPException(status_code=502, detail=result["error"])


@app.post("/scheduler/run-weekly-digests")
def trigger_scheduled_digests_now() -> dict[str, Any]:
    """Manually trigger the per-customer scheduled weekly digest sweep."""
    results = run_scheduled_weekly_digests_for_all_customers()
    return {"ran_for_customers": len(results), "results": results}


@app.post("/scheduler/run-outcome-tracking")
def trigger_outcome_tracking_now() -> dict[str, Any]:
    """Manually trigger the +7d / +14d GSC outcome tracking follow-up check."""
    results = run_onpage_outcome_tracking()
    return {"snapshots_recorded": len(results), "results": results}


# ----------------------------------------------------------------------
# Proposals & Human Approval Endpoints (Scoped to customer_id)
# ----------------------------------------------------------------------
@app.get("/proposals")
def get_proposals(
    customer_id: int | None = None,
    client_id: str | None = None,
    status: str | None = None,
    agent_name: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> list[dict[str, Any]]:
    proposals = list_proposals(
        customer_id=customer_id,
        client_id=client_id,
        status=status,
        agent_name=agent_name,
        limit=limit,
    )
    for p in proposals:
        if p["status"] == "pending":
            p["guardrail"] = check_draft(p["customer_id"], p["after_state"])
    return proposals


@app.get("/proposals/{proposal_id}")
def get_proposal_detail(proposal_id: str) -> dict[str, Any]:
    prop = get_proposal(proposal_id)
    if prop is None:
        raise HTTPException(status_code=404, detail=f"Proposal '{proposal_id}' not found.")
    return prop


@app.post("/proposals/{proposal_id}/decide")
def decide_proposal(proposal_id: str, body: DecisionRequest) -> dict[str, Any]:
    try:
        updated = record_decision(
            proposal_id=proposal_id,
            decision=body.decision,
            actor=body.actor,
            notes=body.notes,
            edited_after_state=body.edited_after_state,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ApprovalBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    resume_res = resume_proposal_decision(
        thread_id=updated["thread_id"],
        proposal_id=proposal_id,
        decision=body.decision,
        actor=body.actor,
        notes=body.notes,
        edited_after_state=body.edited_after_state,
    )
    return {
        "proposal": get_proposal(proposal_id) or updated,
        "resume_result": resume_res,
    }


# ----------------------------------------------------------------------
# Shared Agency Telegram Webhook Endpoint
# ----------------------------------------------------------------------
@app.post("/webhooks/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    settings = get_settings()
    if settings.telegram_webhook_secret and "your-random" not in settings.telegram_webhook_secret:
        if x_telegram_bot_api_secret_token != settings.telegram_webhook_secret:
            raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret token.")

    payload = await request.json()
    tg = TelegramApprovalConnector()
    try:
        return await tg.process_webhook_update(payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ----------------------------------------------------------------------
# Audit Log Endpoint (Scoped to customer_id)
# ----------------------------------------------------------------------
@app.get("/audit-logs")
def get_audit_logs(
    customer_id: int | None = None,
    client_id: str | None = None,
    proposal_id: str | None = None,
    agent_name: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    actor: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    return list_audit_logs(
        customer_id=customer_id,
        client_id=client_id,
        proposal_id=proposal_id,
        agent_name=agent_name,
        event_type=event_type,
        status=status,
        actor=actor,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )


# ======================================================================
# CLIENT PORTAL  — /portal/*
# ======================================================================
_PORTAL_COOKIE = "leap_portal_session"


def _portal_customer_id(request: Request) -> int | None:
    """Extract customer_id from the portal session cookie. Returns None if invalid."""
    token = request.cookies.get(_PORTAL_COOKIE)
    if not token:
        return None
    payload = verify_session_token(token, audience=PORTAL_AUDIENCE)
    if not payload:
        return None
    try:
        customer_id = int(str(payload["sub"]).split(":", 1)[0])
    except (KeyError, ValueError):
        return None

    # Checked on every request, so switching access off (or setting a new password) ends open sessions.
    from db.models import Customer
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        if cust is None or not cust.portal_enabled or payload["sub"] != _portal_session_subject(cust):
            return None
    return customer_id


def _portal_session_subject(cust) -> str:
    """Tie a portal session to the password it was opened with."""
    fingerprint = hashlib.sha256((cust.portal_password_hash or "").encode("utf-8")).hexdigest()[:16]
    return f"{cust.id}:{fingerprint}"


def _require_portal(request: Request) -> int:
    cid = _portal_customer_id(request)
    if cid is None:
        raise HTTPException(status_code=401, detail="Portal session required.")
    return cid


# ── Static pages ──────────────────────────────────────────────────────

@app.get("/portal/login", response_class=HTMLResponse, include_in_schema=False)
def portal_login_page():
    return _render_html_page("portal_login.html")


@app.get("/portal/dashboard", response_class=HTMLResponse, include_in_schema=False)
def portal_dashboard_page(request: Request):
    if _portal_customer_id(request) is None:
        return RedirectResponse(url="/portal/login", status_code=302)
    return _render_html_page("portal.html")


@app.get("/portal", include_in_schema=False)
def portal_root(request: Request):
    if _portal_customer_id(request) is not None:
        return RedirectResponse(url="/portal/dashboard", status_code=302)
    return RedirectResponse(url="/portal/login", status_code=302)


# ── Auth ──────────────────────────────────────────────────────────────

class PortalLoginRequest(BaseModel):
    username: str
    password: str


@app.post("/portal/auth/login")
def portal_login(body: PortalLoginRequest) -> JSONResponse:
    from core.auth import verify_password, create_session_token
    with get_db() as db:
        from db.models import Customer
        from sqlalchemy import select
        cust = db.scalars(
            select(Customer).where(Customer.portal_username == body.username.strip())
        ).first()
        if cust is None or not cust.portal_enabled:
            raise HTTPException(status_code=401, detail="Invalid username or password.")
        if not cust.portal_password_hash:
            raise HTTPException(status_code=401, detail="Portal access not configured.")
        if not verify_password(body.password, cust.portal_password_hash):
            raise HTTPException(status_code=401, detail="Invalid username or password.")
        token = create_session_token(_portal_session_subject(cust), ttl_hours=24, audience=PORTAL_AUDIENCE)
        resp = JSONResponse(content={"authenticated": True, "customer_id": cust.id})
        resp.set_cookie(key=_PORTAL_COOKIE, value=token, httponly=True, samesite="lax", secure=False, max_age=86400)
        return resp


@app.post("/portal/auth/logout")
def portal_logout() -> JSONResponse:
    resp = JSONResponse(content={"authenticated": False})
    resp.delete_cookie(key=_PORTAL_COOKIE)
    return resp


# ── API data endpoints (requires portal session) ───────────────────────

@app.get("/portal/api/overview")
def portal_overview(request: Request) -> dict[str, Any]:
    customer_id = _require_portal(request)
    from core.customers import get_customer_integrations
    from db.models import Customer, CustomerMetricsSnapshot, ProposalRecord
    from sqlalchemy import desc, select
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        if cust is None:
            raise HTTPException(status_code=404, detail="Customer not found.")
        cfg = get_customer_integrations(customer_id)

        # Latest snapshot
        snap = db.scalars(
            select(CustomerMetricsSnapshot)
            .where(CustomerMetricsSnapshot.customer_id == customer_id)
            .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
        ).first()

        # Pending proposals
        pending_count = db.query(ProposalRecord).filter(
            ProposalRecord.customer_id == customer_id,
            ProposalRecord.status == "pending",
            ProposalRecord.mock.is_not(True),
        ).count()

        # Health score (same algo as alerts.py)
        def _health(s, pending, status):
            score = 100
            if status == "paused": score -= 25
            if s is None or s.seo_authority is None: score -= 20
            elif s.seo_authority < 20: score -= 10
            if s and s.reputation_avg is not None and s.reputation_avg < 4.0: score -= 10
            if pending > 5: score -= 15
            elif pending > 2: score -= 7
            return max(0, min(100, score))

        health = _health(snap, pending_count, cust.status)
        flags = {k: bool(cfg.get(k)) for k in ("seo_live", "google_ads_live", "meta_ads_live", "content_live", "geo_live", "seo_provider_enabled", "wordpress_enabled")}

        return {
            "customer_id": customer_id,
            "customer_name": cust.name,
            "portal_username": cust.portal_username,
            "website_url": cust.website_url or "",
            "industry": cust.industry or "",
            "status": cust.status,
            "health_score": health,
            "seo_authority": snap.seo_authority if snap else None,
            "reputation_avg": snap.reputation_avg if snap else None,
            "organic_keywords": snap.organic_keywords if snap else None,
            "organic_traffic": snap.organic_traffic if snap else None,
            "review_count": snap.review_count if snap else None,
            "last_snapshot_date": str(snap.snapshot_date) if snap and snap.snapshot_date else None,
            "pending_proposals": pending_count,
            "can_approve": bool(cust.portal_can_approve),
            "flags": flags,
        }


@app.get("/portal/api/value")
def portal_value(request: Request) -> dict[str, Any]:
    """What was done for this client in the last 30 days. Agency rates and staff names are left out."""
    customer_id = _require_portal(request)
    ledger = build_ledger(customer_id=customer_id, days=30)
    visibility = visibility_summary(customer_id)
    return {
        "totals": ledger["totals"],
        "changes": [{k: c[k] for k in ("title", "status", "when")} for c in ledger["changes"][:10]],
        "visibility": {k: visibility[k] for k in ("answers_counted", "mention_rate", "share_of_voice")},
    }


@app.get("/portal/api/metrics-history")
def portal_metrics_history(request: Request, limit: int = Query(30, ge=1, le=90)) -> list[dict[str, Any]]:
    customer_id = _require_portal(request)
    from db.models import CustomerMetricsSnapshot
    from sqlalchemy import desc, select
    with get_db() as db:
        rows = db.scalars(
            select(CustomerMetricsSnapshot)
            .where(CustomerMetricsSnapshot.customer_id == customer_id)
            .order_by(desc(CustomerMetricsSnapshot.snapshot_date))
            .limit(limit)
        ).all()
        return [
            {
                "snapshot_date": str(r.snapshot_date) if r.snapshot_date else None,
                "seo_authority": r.seo_authority,
                "reputation_avg": r.reputation_avg,
                "organic_keywords": r.organic_keywords,
                "organic_traffic": r.organic_traffic,
                "review_count": r.review_count,
            }
            for r in rows
        ]


def _portal_proposal_changes(before: dict | None, after: dict | None) -> list[dict[str, str]]:
    """Compact current-vs-proposed rows for a proposal, safe to show a client."""
    def show(value: Any) -> str:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        return text if len(text) <= 300 else text[:297] + "…"

    before, after = before or {}, after or {}
    return [
        {"field": key.replace("_", " ").title(), "before": show(before[key]) if key in before else "", "after": show(val)}
        for key, val in list(after.items())[:6]
    ]


@app.get("/portal/api/proposals")
def portal_proposals(request: Request) -> list[dict[str, Any]]:
    customer_id = _require_portal(request)
    from db.models import Customer, ProposalRecord
    from sqlalchemy import desc, select
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        can_approve = bool(cust and cust.portal_can_approve)
        rows = db.scalars(
            select(ProposalRecord)
            .where(ProposalRecord.customer_id == customer_id, ProposalRecord.mock.is_not(True))
            .order_by(desc(ProposalRecord.created_at))
            .limit(50)
        ).all()
        return [
            {
                "id": r.proposal_id,
                "title": r.title,
                "description": r.summary,
                "rationale": r.rationale,
                "channel": r.channel,
                "action_type": r.action_type,
                "impact_estimate": r.impact_estimate,
                "confidence": r.confidence,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "decided_by": (
                    None if not r.decided_by
                    else "You" if r.decided_by.startswith("client:") else "Your agency"
                ),
                "decision_notes": r.decision_notes,
                "changes": _portal_proposal_changes(r.before_state, r.after_state),
                "can_decide": can_approve and r.status == "pending",
            }
            for r in rows
        ]


class PortalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    notes: str | None = Field(default=None, max_length=1000)


def _notify_agency_of_client_decision(customer_name: str, title: str, decision: str, notes: str | None) -> None:
    try:
        from connectors.telegram import send_telegram_message
        verb = "approved ✅" if decision == "approve" else "rejected ❌"
        text = f"Client decision — {customer_name}\n“{title}” was {verb} in the client portal."
        if notes:
            text += f"\nNote: {notes}"
        send_telegram_message(text)
    except Exception as exc:
        logger.info("Telegram notice for client decision skipped: %s", exc)


@app.post("/portal/api/proposals/{proposal_id}/decide")
def portal_decide_proposal(
    proposal_id: str, body: PortalDecisionRequest, request: Request, background: BackgroundTasks
) -> dict[str, Any]:
    """Client approves or rejects one of their own pending proposals (only if the agency enabled it)."""
    customer_id = _require_portal(request)
    from db.models import Customer, ProposalRecord
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        if cust is None or not cust.portal_can_approve:
            raise HTTPException(status_code=403, detail="Approvals are not enabled for your account. Please contact your account manager.")
        rec = db.get(ProposalRecord, proposal_id)
        if rec is None or rec.customer_id != customer_id or rec.mock:
            raise HTTPException(status_code=404, detail="Proposal not found.")
        if rec.status != "pending":
            raise HTTPException(status_code=409, detail=f"This proposal was already {rec.status.replace('_', ' ')}.")
        actor = f"client:{cust.portal_username}"
        thread_id, title, cust_name = rec.thread_id, rec.title, cust.name

    notes = (body.notes or "").strip() or None
    try:
        record_decision(proposal_id=proposal_id, decision=body.decision, actor=actor, notes=notes)
    except ClientPaused as exc:
        raise HTTPException(
            status_code=409, detail="Approvals are paused on your account. Please contact your account manager."
        ) from exc
    except GuardrailBlocked as exc:
        raise HTTPException(
            status_code=409, detail="Your agency is still revising this draft, so it cannot be approved yet."
        ) from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    follow_up_failed = False
    try:
        resume_proposal_decision(
            thread_id=thread_id, proposal_id=proposal_id, decision=body.decision, actor=actor, notes=notes
        )
    except Exception:
        logger.exception("Resuming workflow after client decision failed (proposal %s).", proposal_id)
        follow_up_failed = True

    background.add_task(_notify_agency_of_client_decision, cust_name, title, body.decision, notes)
    updated = get_proposal(proposal_id) or {}
    return {
        "proposal_id": proposal_id,
        "status": updated.get("status"),
        "needs_agency_follow_up": follow_up_failed,
    }


# ── Reports (portal) ───────────────────────────────────────────────────

def _portal_report_period(period: str) -> tuple[str, str]:
    from core.report_schedule import PERIOD_CHOICES, report_window
    if period not in PERIOD_CHOICES:
        raise HTTPException(status_code=400, detail=f"period must be one of {', '.join(PERIOD_CHOICES)}.")
    return report_window(period)


@app.get("/portal/api/report-summary")
def portal_report_summary(request: Request, period: str = Query("7d")) -> dict[str, Any]:
    customer_id = _require_portal(request)
    start, end = _portal_report_period(period)
    report = build_customer_weekly_report(customer_id=customer_id, start_date=start, end_date=end)
    from db.models import Customer
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        schedule, last_sent = (cust.report_schedule or "off"), cust.last_report_sent_at
        has_email = bool(cust.contact_email)
    return {
        "period": {"key": period, **report["period"]},
        "summary": report["summary"],
        "has_any_data": report["has_any_data"],
        "email_schedule": schedule if has_email else "off",
        "last_emailed_at": last_sent.isoformat() if last_sent else None,
    }


@app.get("/portal/report", response_class=HTMLResponse, include_in_schema=False)
def portal_report_page(request: Request, period: str = Query("7d")):
    customer_id = _portal_customer_id(request)
    if customer_id is None:
        return RedirectResponse(url="/portal/login", status_code=302)
    start, end = _portal_report_period(period)
    report = build_customer_weekly_report(customer_id=customer_id, start_date=start, end_date=end)
    return _render_white_label_report_html(report)


# ── Agency: manage portal credentials per customer ─────────────────────

class PortalCredentialsRequest(BaseModel):
    username: str
    password: str
    enabled: bool = True


@app.put("/customers/{customer_id}/portal-credentials")
def set_portal_credentials(customer_id: int, body: PortalCredentialsRequest) -> dict[str, Any]:
    """Agency admin: set/reset client portal login credentials for a customer."""
    from core.auth import hash_password
    from db.models import Customer
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        if cust is None:
            raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
        username = body.username.strip()
        if not username:
            raise HTTPException(status_code=400, detail="Username cannot be empty.")
        # Check uniqueness across other customers
        from sqlalchemy import select
        conflict = db.scalars(
            select(Customer).where(Customer.portal_username == username, Customer.id != customer_id)
        ).first()
        if conflict:
            raise HTTPException(status_code=409, detail=f"Username '{username}' is already in use by another customer.")
        cust.portal_username = username
        cust.portal_password_hash = hash_password(body.password)
        cust.portal_enabled = body.enabled
        cust_name = cust.name
        db.flush()
    try:
        log_event(
            event_type="portal_credentials_updated",
            customer_id=customer_id,
            client_id=f"customer-{customer_id}",
            agent_name="system",
            actor="agency_admin",
            summary=f"[{cust_name}] Client portal credentials updated. Enabled: {body.enabled}.",
            details={"portal_username": username, "portal_enabled": body.enabled},
        )
    except Exception:
        pass
    return {"customer_id": customer_id, "portal_username": username, "portal_enabled": body.enabled,
            "portal_url": "/portal/login"}
