# Marketing Automation Leap

An agentic marketing-automation platform for mid-sized agencies built with **Python 3.11, FastAPI, SQLite, LangGraph, and Anthropic Claude**. Every write action produces a structured diff proposal that pauses for human approval via Telegram inline buttons, then executes with full audit logging.

---

## Live Features

| Feature | Status | Notes |
|---|---|---|
| Dashboard KPI strip | ✅ Live | Authority, Reputation, Keywords, Open Deals |
| Agency Overview page | ✅ Live | Health scores, pending actions, all customers |
| HubSpot CRM (read) | ✅ Live | Open deals pulled via Private App token |
| Review Reply drafts | ✅ Live | LLM drafts via Telegram Approve/Reject |
| Email digest delivery | ✅ Live | SMTP send to client contact |
| Phase 1 SEO Agent | ✅ Live | GSC, GA4, PageSpeed, Semrush/Ahrefs |
| Telegram approval channel | ✅ Live | Inline Approve / Edit / Reject |
| Phase 2 Google Ads | 🔧 Skeleton | Demo data fixtures |
| Phase 3 Meta Ads | 🔧 Skeleton | Demo data fixtures |
| Phase 5 Content Agent | 🔧 Skeleton | Social post + email drafts |

---

## Project Layout

```
marketing-automation-mvp/
├── agents/
│   ├── orchestrator.py            # LangGraph StateGraph routing
│   ├── seo_visibility_agent.py    # Phase 1 SEO + reputation + GEO
│   ├── review_reply_agent.py      # LLM review reply drafts
│   ├── google_ads_agent.py        # Phase 2 skeleton
│   ├── meta_ads_agent.py          # Phase 3 skeleton
│   └── content_agent.py           # Phase 5 skeleton
├── connectors/
│   ├── telegram.py                # Telegram Bot API + webhooks
│   ├── hubspot.py                 # HubSpot CRM v3 (read-only)
│   ├── email_sender.py            # SMTP digest delivery
│   ├── gsc_ga4.py                 # Search Console + GA4
│   ├── pagespeed.py               # PageSpeed Insights
│   ├── seo_data_provider.py       # Semrush / Ahrefs
│   ├── wordpress_cms.py           # WordPress REST API
│   ├── google_business_profile.py # GBP reviews
│   ├── trustpilot.py              # Trustpilot reviews
│   └── geo_visibility.py          # GEO/AI visibility slot
├── core/
│   ├── agency_config.py           # DB-backed agency-wide settings
│   ├── customers.py               # Multi-tenant customer CRUD
│   ├── approval.py                # Human-in-the-loop gate
│   ├── audit_log.py               # Immutable audit trail
│   ├── auth.py                    # Session auth (admin/leap-agency-demo)
│   └── llm.py                     # Claude / OpenAI / Gemini helper
├── api/
│   ├── main.py                    # FastAPI app + APScheduler
│   ├── dashboard.html             # Per-customer control centre
│   ├── overview.html              # Agency-wide health view
│   ├── settings.html              # Customer settings & integrations
│   ├── reports.html               # White-label PDF reports
│   ├── insights.html              # Insights explorer
│   ├── history.html               # Run history
│   └── admin.html                 # Agency admin panel
├── db/
│   ├── database.py                # SQLAlchemy + get_db() context manager
│   ├── models.py                  # All ORM models
│   └── migrations/                # Alembic migrations
├── tests/
├── alembic.ini
├── .env.example
└── requirements.txt
```

---

## Quick Start (Local)

### 1. Install dependencies

```bash
cd marketing-automation-mvp
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
```

Minimum required variables (see `.env.example` for the full list):

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Claude LLM key |
| `TELEGRAM_BOT_TOKEN` | From @BotFather |
| `TELEGRAM_CHAT_ID` | Your approval channel chat ID |
| `DATABASE_URL` | SQLite (`sqlite:///./local_demo.sqlite`) or Postgres |

### 3. Start the server

```bash
uvicorn api.main:app --reload --port 8765
```

Login at `http://localhost:8765/login` — default credentials: **admin / leap-agency-demo**

---

## Key Endpoints

| Endpoint | Description |
|---|---|
| `GET /` | Dashboard (per-customer control centre) |
| `GET /overview` | Agency overview (all customers, health scores) |
| `GET /settings` | Customer settings & integrations |
| `GET /health` | DB health, phase flags, connector status |
| `POST /agents/seo-visibility/weekly-digest` | Run weekly digest + Telegram push |
| `POST /customers/{id}/digest/send` | Email latest digest to client contact |
| `POST /customers/{id}/review-replies/scan` | Scan & draft review replies |
| `GET /agency/overview` | JSON — all customers, health scores, KPIs |
| `GET /proposals` | Staged proposals awaiting approval |
| `POST /webhooks/telegram` | Telegram webhook for inline button callbacks |
| `GET /audit-logs` | Full audit trail |

---

## Scheduler Jobs (APScheduler)

| Job | Schedule | Description |
|---|---|---|
| `weekly_seo_digest` | Monday 09:00 UTC | Per-customer SEO digest + Telegram |
| `onpage_outcome_tracking` | Daily 07:00 UTC | +7d/+14d GSC outcome checks |
| `daily_kpi_snapshots` | Daily 06:00 UTC | Store KPI snapshot for trending |
| `review_reply_check` | Daily 10:00 + 18:00 UTC | Scan reviews + draft replies |

---

## VPS Deployment (Hostinger)

See the [Deployment Guide](#deployment) section — covers nginx reverse proxy, systemd service, and SSL via Let's Encrypt.

---

## Running Tests

```bash
pytest -v
```
