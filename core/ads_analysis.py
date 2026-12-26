"""Ad diagnosis from Google Ads or Meta Ads figures, uploaded as a file or pulled from the platform.

Everything here is ordinary, repeatable arithmetic on the rows, so each finding can be checked
against the ad platform. Nothing is changed in any ad account: an approved action is applied by
a person.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

from sqlalchemy import desc, select

from core.brand import get_profile, phrase_pattern
from core.state import Proposal
from db.database import get_db
from db.models import AdsReport, Customer, ProposalRecord

MAX_CHARS = 5_000_000
MAX_ROWS = 20_000
AGENT_NAME = "ads_analyst"

# Header names as the two platforms export them, lower-cased and without the "(INR)" suffix.
COLUMNS = {
    "term": ("search term",),
    "campaign": ("campaign", "campaign name"),
    "ad_group": ("ad group", "ad group name"),
    "ad_set": ("ad set name",),
    "ad": ("ad name",),
    "cost": ("cost", "amount spent", "spend"),
    "clicks": ("clicks", "link clicks", "clicks (all)"),
    "impressions": ("impr.", "impressions", "impr"),
    "conversions": ("conversions", "results", "conv."),
    "value": ("conv. value", "total conv. value", "conversion value", "purchases conversion value"),
    "frequency": ("frequency",),
    "ctr": ("ctr", "ctr (link click-through rate)", "ctr (all)"),
    "status": ("added/excluded",),
    "currency": ("currency code", "currency"),
    "starts": ("reporting starts",),
    "ends": ("reporting ends",),
}

# Words that mean the searcher is not buying. Only used for searches that never converted.
NOT_BUYING = ("free", "job", "jobs", "salary", "vacancy", "career", "careers", "internship", "course", "tutorial",
              "pdf", "meaning", "definition", "diy", "torrent", "crack")

SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "AUD": "A$", "CAD": "C$", "SGD": "S$"}


class ExportError(ValueError):
    """The file cannot be analysed; the message says what to change."""


def money(amount: float | None, currency: str = "") -> str:
    if amount is None:
        return "—"
    text = f"{amount:,.0f}" if amount >= 100 else f"{amount:,.2f}"
    symbol = SYMBOLS.get(currency)
    return f"{symbol}{text}" if symbol else f"{currency} {text}".strip()


def _number(value: str | None) -> float:
    cleaned = re.sub(r"[^0-9.\-]", "", str(value or "").replace(",", ""))
    try:
        return max(0.0, float(cleaned))
    except ValueError:
        return 0.0


def _header_key(cell: str) -> tuple[str, str]:
    """('amount spent', 'INR') for 'Amount spent (INR)'."""
    text = " ".join(cell.strip().lower().split())
    match = re.fullmatch(r"(.+?)\s*\(([a-z]{3})\)", text)
    if match and match.group(2) != "all":
        return match.group(1), match.group(2).upper()
    return text, ""


def parse_export(text: str) -> dict[str, Any]:
    """Recognise the export and read its rows. Google puts title lines above the header and totals below."""
    text = (text or "").lstrip("\ufeff")
    if not text.strip():
        raise ExportError("The file is empty.")
    if len(text) > MAX_CHARS:
        raise ExportError("The file is too large. Export a shorter date range.")
    delimiter = "\t" if "\t" in text[:5000] else ","
    lines = list(csv.reader(io.StringIO(text), delimiter=delimiter))

    header_at, columns, currency = None, {}, ""
    for index, line in enumerate(lines[:15]):
        found: dict[str, int] = {}
        for position, cell in enumerate(line):
            name, code = _header_key(cell)
            for field, names in COLUMNS.items():
                if name in names and field not in found:
                    found[field] = position
                    if field == "cost" and code:
                        currency = code
        if "cost" in found and ({"term", "campaign", "ad_set", "ad"} & found.keys()):
            header_at, columns = index, found
            break
    if header_at is None:
        raise ExportError("This does not look like a Google Ads or Meta Ads export. It needs a header row with "
                          "a cost or amount spent column and a search term, campaign, ad set or ad column.")
    if "conversions" not in columns:
        raise ExportError("The export has no Conversions (Google) or Results (Meta) column, so wasted spend cannot "
                          "be worked out. Add that column in the ad platform and export again.")

    meta = bool({"ad_set", "ad"} & columns.keys()) or "frequency" in columns or "starts" in columns \
        or _header_key(lines[header_at][columns["cost"]])[0] == "amount spent"
    if meta:
        platform, kind = "meta", "ads" if "ad" in columns else "ad_sets" if "ad_set" in columns else "campaigns"
    else:
        platform, kind = "google", "search_terms" if "term" in columns else "campaigns"
    name_field = {"search_terms": "term", "ads": "ad", "ad_sets": "ad_set", "campaigns": "campaign"}[kind]
    if name_field not in columns:
        raise ExportError("The export has no name column for its rows.")

    rows: dict[tuple, dict[str, Any]] = {}
    dates: list[str] = []
    for line in lines[header_at + 1:][:MAX_ROWS]:
        def cell(field: str) -> str:
            position = columns.get(field)
            return line[position].strip() if position is not None and position < len(line) else ""

        name = cell(name_field)
        if not name or name.lower().startswith("total") or (line and line[0].lower().startswith("total")):
            continue
        currency = currency or cell("currency")[:3].upper()
        dates += [d for d in (cell("starts"), cell("ends")) if re.match(r"\d{4}-\d{2}-\d{2}$", d)]
        key = (name.lower(), cell("campaign").lower(), cell("ad_group").lower(), cell("ad_set").lower())
        row = rows.setdefault(key, {
            "name": name, "campaign": cell("campaign"), "ad_group": cell("ad_group"), "ad_set": cell("ad_set"),
            "status": cell("status").lower(), "cost": 0.0, "clicks": 0.0, "impressions": 0.0, "conversions": 0.0,
            "value": 0.0, "_freq": 0.0, "_ctr": 0.0, "_weight": 0.0,
        })
        impressions = _number(cell("impressions"))
        for field in ("cost", "clicks", "conversions", "value"):
            row[field] += _number(cell(field))
        row["impressions"] += impressions
        weight = impressions or 1.0
        row["_freq"] += _number(cell("frequency")) * weight
        row["_ctr"] += _number(cell("ctr")) * weight
        row["_weight"] += weight
    if not rows:
        raise ExportError("The export has a header row but no data rows.")

    for row in rows.values():
        row["frequency"] = round(row.pop("_freq") / row["_weight"], 2) if "frequency" in columns else None
        ctr = row.pop("_ctr") / row.pop("_weight")
        if "ctr" not in columns:
            ctr = 100 * row["clicks"] / row["impressions"] if row["impressions"] else 0.0
        row["ctr"] = round(ctr, 2)

    period = f"{min(dates)} to {max(dates)}" if dates else ""
    if not period:
        for line in lines[:header_at]:
            joined = " ".join(line).strip()
            if re.search(r"\d{4}.*[-–].*\d{4}", joined):
                period = joined[:80]
    return {"platform": platform, "kind": kind, "currency": currency, "period": period, "rows": list(rows.values()),
            "has_status": "status" in columns}


def _finding(severity: str, title: str, detail: str = "", amount: float | None = None) -> dict[str, Any]:
    return {"severity": severity, "title": title, "detail": detail,
            "amount": round(amount, 2) if amount is not None else None}


def _quoted(name: str) -> str:
    return f"“{name}”"


def analyse(parsed: dict[str, Any], *, brand_terms: list[str] | None = None,
            target_cpa: float | None = None, handled: dict[str, set[str]] | None = None) -> dict[str, Any]:
    """Findings, proposed actions and headline figures for one export.

    ``handled`` holds search terms already approved or rejected, so they are not proposed again.
    """
    rows, currency, kind = parsed["rows"], parsed["currency"], parsed["kind"]
    fmt = lambda amount: money(amount, currency)  # noqa: E731
    spend = sum(r["cost"] for r in rows)
    conversions = sum(r["conversions"] for r in rows)
    value = sum(r["value"] for r in rows)
    average = spend / conversions if conversions else None
    benchmark = target_cpa or average
    benchmark_name = "your target" if target_cpa else "the account average"
    zero = [r for r in rows if not r["conversions"]]
    totals = {
        "spend": round(spend, 2), "conversions": round(conversions, 2), "value": round(value, 2),
        "clicks": int(sum(r["clicks"] for r in rows)), "impressions": int(sum(r["impressions"] for r in rows)),
        "cost_per_conversion": round(average, 2) if average else None,
        "return_on_spend": round(value / spend, 2) if value and spend else None,
        "spend_without_conversions": round(sum(r["cost"] for r in zero), 2),
        "rows": len(rows), "flagged_spend": 0.0,
    }
    findings: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    negatives: list[dict[str, str]] = []
    winners: list[dict[str, Any]] = []

    if spend and not conversions:
        findings.append(_finding(
            "high", "No conversions are recorded for any row",
            "Check that conversion tracking is set up before blocking searches or pausing anything.", spend))

    if kind == "search_terms":
        _search_terms(rows, brand_terms or [], benchmark, bool(conversions), fmt, totals, findings, actions,
                      negatives, winners, handled or {})
    else:
        _ad_rows(parsed, rows, benchmark, benchmark_name, bool(conversions), fmt, totals, findings, actions)

    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order[f["severity"]], -(f["amount"] or 0)))
    totals["flagged_spend"] = round(totals["flagged_spend"], 2)
    return {"totals": totals, "findings": findings, "actions": actions, "negatives": negatives, "winners": winners,
            "target_cpa": target_cpa}


def _search_terms(rows: list[dict[str, Any]], brand_terms: list[str], benchmark: float | None, converts: bool,
                  fmt, totals: dict, findings: list, actions: list, negatives: list, winners: list,
                  handled: dict[str, set[str]]) -> None:
    brand = [phrase_pattern(t) for t in brand_terms if t]
    junk = [(word, phrase_pattern(word)) for word in NOT_BUYING]
    wasted: list[tuple[dict[str, Any], str]] = []
    for row in rows:
        term = row["name"]
        if "excluded" in row["status"] or any(p.search(term) for p in brand):
            continue
        if row["conversions"]:
            cpa = row["cost"] / row["conversions"]
            if not benchmark or cpa <= benchmark:
                winners.append({"term": term, "campaign": row["campaign"], "conversions": round(row["conversions"], 2),
                                "cost": round(row["cost"], 2), "cpa": round(cpa, 2),
                                "added": row["status"].startswith("added")})
            continue
        word = next((w for w, p in junk if p.search(term)), None)
        if word and row["cost"]:
            wasted.append((row, f"contains “{word}”"))
        elif converts and row["cost"] and (row["clicks"] >= 5 or (benchmark and row["cost"] >= benchmark / 2)):
            wasted.append((row, f"{int(row['clicks'])} clicks and no conversion"))

    wasted.sort(key=lambda item: -item[0]["cost"])
    winners.sort(key=lambda w: (-w["conversions"], w["cpa"]))
    if wasted:
        total = sum(r["cost"] for r, _ in wasted)
        totals["flagged_spend"] = total
        for row, reason in wasted[:300]:
            negatives.append({"term": row["name"], "campaign": row["campaign"], "reason": reason,
                              "cost": round(row["cost"], 2), "clicks": int(row["clicks"])})
        top = ", ".join(f"{_quoted(r['name'])} ({fmt(r['cost'])})" for r, _ in wasted[:3])
        no_campaign = "" if any(n["campaign"] for n in negatives) else \
            " The export has no Campaign column; add it and upload again to get a file ready for Google Ads Editor."
        findings.append(_finding("high", f"{fmt(total)} went to {len(wasted)} searches that are unlikely to buy",
                                 f"Biggest: {top}.{no_campaign}", total))
        done = handled.get("ads_negative_keywords", set())
        open_rows = [n for n in negatives if n["term"].lower() not in done]
        unique = list(dict.fromkeys(n["term"] for n in open_rows))
        if unique:
            open_total = sum(n["cost"] for n in open_rows)
            biggest = ", ".join(f"{_quoted(n['term'])} ({fmt(n['cost'])})" for n in open_rows[:3])
            actions.append({
                "action_type": "ads_negative_keywords",
                "title": f"Block {len(unique)} wasted search terms ({fmt(open_total)} with no conversion)",
                "summary": f"Add them as exact negative keywords. Biggest: {biggest}.",
                "after": {"negative_keywords": "\n".join(f"[{t}]" for t in unique)},
            })
    new_terms = [w for w in winners
                 if not w["added"] and w["term"].lower() not in handled.get("ads_add_keywords", set())]
    if winners:
        best = winners[0]
        findings.append(_finding(
            "medium", f"{len(winners)} searches convert at or below the usual cost",
            f"Best: {_quoted(best['term'])}, {best['conversions']:g} conversion(s) at {fmt(best['cpa'])} each."))
    if new_terms:
        actions.append({
            "action_type": "ads_add_keywords",
            "title": f"Add {len(new_terms[:20])} converting searches as keywords",
            "summary": "They already bring conversions but are not keywords yet, so bids cannot be set for them.",
            "after": {"keywords_to_add": "\n".join(f"[{w['term']}]" for w in new_terms[:20])},
        })


def _ad_rows(parsed: dict[str, Any], rows: list[dict[str, Any]], benchmark: float | None, benchmark_name: str,
             converts: bool, fmt, totals: dict, findings: list, actions: list) -> None:
    """Campaigns, ad sets and ads: nothing to show for the money, too expensive, worth more, or tired."""
    meta = parsed["platform"] == "meta"
    noun = {"campaigns": "campaign", "ad_sets": "ad set", "ads": "ad"}[parsed["kind"]]
    spend = totals["spend"]
    ctrs = [r["ctr"] for r in rows if r["impressions"]]
    usual_ctr = median(ctrs) if ctrs else 0.0
    dead, dear, good, tired = [], [], [], []
    for row in rows:
        if not row["cost"]:
            continue
        if not row["conversions"]:
            if converts and row["cost"] >= min(benchmark or spend, max(spend * 0.05, (benchmark or 0) / 2)):
                dead.append(row)
        elif benchmark:
            cpa = row["cost"] / row["conversions"]
            if cpa > benchmark * 1.4:
                dear.append((row, cpa))
            elif cpa < benchmark * 0.8 and row["conversions"] >= 3:
                good.append((row, cpa))
        # An ad already proposed for pausing is not also sent for a new creative.
        if meta and row not in dead and (row["frequency"] or 0) >= 3 and (len(ctrs) < 2 or row["ctr"] <= usual_ctr):
            tired.append(row)

    dead.sort(key=lambda r: -r["cost"])
    dear.sort(key=lambda item: -item[0]["cost"])
    good.sort(key=lambda item: item[1])
    totals["flagged_spend"] = sum(r["cost"] for r in dead)

    for row in dead[:5]:
        findings.append(_finding("high", f"{_quoted(row['name'])} spent {fmt(row['cost'])} with no conversion",
                                 f"{int(row['clicks'])} clicks.", row["cost"]))
        actions.append({
            "action_type": "ads_pause", "title": f"Pause {noun} {_quoted(row['name'])}",
            "summary": f"It spent {fmt(row['cost'])} and recorded no conversion in this export.",
            "after": {"change": f"Pause the {noun}, or rework its targeting and message."},
        })
    for row, cpa in dear[:5]:
        findings.append(_finding(
            "medium", f"{_quoted(row['name'])} costs {fmt(cpa)} per conversion",
            f"{benchmark_name.capitalize()} is {fmt(benchmark)}.", row["cost"]))
    for row in tired[:5]:
        findings.append(_finding(
            "medium", f"{_quoted(row['name'])} looks tired: seen {row['frequency']:g} times per person",
            f"Click rate {row['ctr']:g}% against a usual {usual_ctr:g}%.", row["cost"]))
        actions.append({
            "action_type": "ads_creative_refresh", "title": f"Refresh the creative in {_quoted(row['name'])}",
            "summary": f"People have seen it {row['frequency']:g} times on average and clicks are falling behind.",
            "after": {"change": "Replace the image or video and the opening line; keep the audience for now."},
        })

    # Budgets are set on campaigns and ad sets, so a single ad is switched off instead.
    if dear and good:
        (worst, worst_cpa), (best, best_cpa) = dear[0], good[0]
        pays = f"{worst['name']} pays {fmt(worst_cpa)} per conversion, {best['name']} pays {fmt(best_cpa)}."
        if noun == "ad":
            title = f"Turn off {_quoted(worst['name'])} and keep {_quoted(best['name'])}"
            summary, change = pays, f"Turn off the ad “{worst['name']}” so the spend goes to better ads such as “{best['name']}”."
        else:
            title = f"Move budget from {_quoted(worst['name'])} to {_quoted(best['name'])}"
            summary = f"{pays} 20% of the first one's spend is about {fmt(worst['cost'] * 0.2)}."
            change = f"Lower “{worst['name']}” by 20% and raise “{best['name']}” by the same amount."
        actions.append({"action_type": "ads_budget_change", "title": title, "summary": summary,
                        "after": {"change": change}})
    elif dear:
        worst, worst_cpa = dear[0]
        verb = f"Turn off {_quoted(worst['name'])}" if noun == "ad" else f"Lower the budget of {_quoted(worst['name'])} by 20%"
        actions.append({
            "action_type": "ads_budget_change", "title": verb,
            "summary": f"It pays {fmt(worst_cpa)} per conversion against {fmt(benchmark)}.",
            "after": {"change": f"{verb}."},
        })
    for row, cpa in good[:3]:
        findings.append(_finding("low", f"{_quoted(row['name'])} is efficient at {fmt(cpa)} per conversion",
                                 "A candidate for more budget."))


# ── Saving, proposals and reading back ────────────────────────────────
def _brand_terms(customer_id: int) -> list[str]:
    with get_db() as db:
        cust = db.get(Customer, customer_id)
        name = re.sub(r"\s*\(.*?\)\s*", " ", cust.name if cust else "").strip()
        domain = re.sub(r"^(https?://)?(www\.)?", "", (cust.website_url or "") if cust else "").split("/")[0]
    stem = domain.split(".")[0]
    return [t for t in [*get_profile(customer_id)["brand_names"], name, stem if len(stem) > 3 else ""] if t]


def _to_dict(row: AdsReport, *, full: bool = True) -> dict[str, Any]:
    data = {
        "id": row.id, "customer_id": row.customer_id, "platform": row.platform, "kind": row.kind,
        "filename": row.filename, "currency": row.currency, "period": row.period, "is_sample": row.is_sample,
        "source": row.source or "upload",
        "totals": row.totals or {}, "findings": row.findings or [],
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if full:
        data["negatives"] = row.negatives or []
        data["winners"] = row.winners or []
    return data


def _withdraw(proposal_id: str) -> None:
    from core.approval import ProposalAlreadyDecided, record_decision

    try:
        record_decision(proposal_id=proposal_id, decision="reject", actor="system",
                        notes="Replaced by newer figures.")
    except ProposalAlreadyDecided:
        pass


def _withdraw_older(customer_id: int, platform: str, kind: str) -> None:
    """Waiting actions from an earlier export of the same report are replaced, not stacked."""
    with get_db() as db:
        waiting = [p.proposal_id for p in db.scalars(select(ProposalRecord).where(
            ProposalRecord.customer_id == customer_id, ProposalRecord.agent_name == AGENT_NAME,
            ProposalRecord.status == "pending")).all()
            if (p.payload or {}).get("platform") == platform and (p.payload or {}).get("kind") == kind]
    for proposal_id in waiting:
        _withdraw(proposal_id)


def _action_key(action_type: str, title: str, after: dict[str, Any]) -> tuple:
    """Two proposals ask for the same thing when they list the same terms, or make the same named change."""
    if action_type in ("ads_negative_keywords", "ads_add_keywords"):
        return action_type, frozenset(line.strip("[] ").lower() for v in after.values() for line in str(v).splitlines())
    return action_type, title


def _history(customer_id: int, platform: str) -> tuple[dict[str, set[str]], set[tuple]]:
    """What a person has already decided: search terms for good, other changes for 30 days."""
    handled: dict[str, set[str]] = {}
    recent: set[tuple] = set()
    since = datetime.now(timezone.utc) - timedelta(days=30)
    with get_db() as db:
        rows = db.scalars(select(ProposalRecord).where(
            ProposalRecord.customer_id == customer_id, ProposalRecord.agent_name == AGENT_NAME,
            ProposalRecord.status != "pending", ProposalRecord.mock.is_not(True))).all()
        for row in rows:
            # Rows the system itself withdrew were never decided by anyone.
            if (row.payload or {}).get("platform") != platform or row.decided_by == "system":
                continue
            key = _action_key(row.action_type, row.title, row.after_state or {})
            if row.action_type in ("ads_negative_keywords", "ads_add_keywords"):
                handled.setdefault(row.action_type, set()).update(key[1])
            elif row.updated_at and row.updated_at.replace(tzinfo=row.updated_at.tzinfo or timezone.utc) > since:
                recent.add(key)
    return handled, recent


def _keep_waiting(customer_id: int, platform: str, kind: str, actions: list[dict[str, Any]],
                  report_id: str) -> list[dict[str, Any]]:
    """A pull runs every day: what is already waiting and still true stays, the rest is withdrawn.

    Returns the actions that still need a new proposal.
    """
    wanted = {_action_key(a["action_type"], a["title"], a["after"]): a for a in actions}
    stale: list[str] = []
    with get_db() as db:
        for row in db.scalars(select(ProposalRecord).where(
                ProposalRecord.customer_id == customer_id, ProposalRecord.agent_name == AGENT_NAME,
                ProposalRecord.status == "pending")).all():
            payload = row.payload or {}
            if payload.get("platform") != platform or payload.get("kind") != kind:
                continue
            if not row.mock and wanted.pop(_action_key(row.action_type, row.title, row.after_state or {}), None):
                row.payload = {**payload, "report_id": report_id}
            else:
                stale.append(row.proposal_id)
    for proposal_id in stale:
        _withdraw(proposal_id)
    return list(wanted.values())


def import_export(customer_id: int, text: str, *, filename: str = "", target_cpa: float | None = None,
                  is_sample: bool = False) -> dict[str, Any]:
    """Analyse one uploaded export, keep the report and put its actions in the approval queue."""
    return import_parsed(customer_id, parse_export(text), filename=filename, target_cpa=target_cpa,
                         is_sample=is_sample)


def import_parsed(customer_id: int, parsed: dict[str, Any], *, filename: str = "", target_cpa: float | None = None,
                  is_sample: bool = False, source: str = "upload") -> dict[str, Any]:
    """The same for rows from any source: ``source`` is "upload" for a file or "api" for a pull."""
    from core.approval import stage_proposal

    platform, kind = parsed["platform"], parsed["kind"]
    live = source == "api"
    handled, recent = _history(customer_id, platform) if live else ({}, set())
    result = analyse(parsed, brand_terms=_brand_terms(customer_id), target_cpa=target_cpa, handled=handled)
    actions = [a for a in result["actions"] if _action_key(a["action_type"], a["title"], a["after"]) not in recent]
    if not live:
        _withdraw_older(customer_id, platform, kind)
    with get_db() as db:
        row = AdsReport(customer_id=customer_id, platform=platform, kind=kind, source=source,
                        filename=filename[:200], currency=parsed["currency"][:8], period=parsed["period"][:80],
                        is_sample=is_sample, totals=result["totals"], findings=result["findings"],
                        negatives=result["negatives"], winners=result["winners"])
        db.add(row)
        db.flush()
        report = _to_dict(row)
    if live:
        actions = _keep_waiting(customer_id, platform, kind, actions, report["id"])

    channel = f"{platform}_ads"
    if is_sample:
        origin = "Sample data"
    else:
        origin = f"Google Ads account {filename}" if live else f"Export {filename or 'upload'}"
        origin += f", {parsed['period']}" if parsed["period"] else ""
    for number, action in enumerate(actions, 1):
        stage_proposal(Proposal(
            customer_id=customer_id, thread_id=f"ads-{report['id']}-{number}", client_id=f"customer-{customer_id}",
            agent_name=AGENT_NAME, channel=channel, action_type=action["action_type"], title=action["title"],
            summary=action["summary"], rationale=origin, after_state=action["after"], confidence=0.8,
            payload={"report_id": report["id"], "platform": platform, "kind": kind, **action["after"]},
            mock=is_sample,
        ))
    return {**report, "proposals_staged": len(actions)}


def get_report(report_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.get(AdsReport, report_id)
        return _to_dict(row) if row else None


def latest_reports(customer_id: int, *, include_sample: bool = True) -> list[dict[str, Any]]:
    """The newest report of each kind."""
    with get_db() as db:
        query = select(AdsReport).where(AdsReport.customer_id == customer_id).order_by(desc(AdsReport.created_at))
        if not include_sample:
            query = query.where(AdsReport.is_sample.is_(False))
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        for row in db.scalars(query.limit(100)).all():
            seen.setdefault((row.platform, row.kind), _to_dict(row))
    return list(seen.values())


def negatives_csv(report: dict[str, Any], terms: list[str] | None = None) -> str:
    """A file Google Ads Editor can import. ``terms`` limits it to what was approved."""
    wanted = None if terms is None else {t.strip().strip("[]").lower() for t in terms}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Campaign", "Keyword", "Criterion Type"])
    for row in report.get("negatives", []):
        if wanted is not None and row["term"].lower() not in wanted:
            continue
        # A cell starting with these would run as a formula if the file is opened in a spreadsheet.
        keyword = row["term"].lstrip("=+-@\t\r ")
        campaign = row["campaign"].lstrip("=+-@\t\r ")
        if keyword:
            writer.writerow([campaign, keyword, "Campaign Negative Exact"])
    return out.getvalue()


# Small made-up exports so the flow can be shown without a real account. Always labelled as sample data.
SAMPLES = {
    "google": """Search terms report
1 November 2026 - 30 November 2026
Search term,Added/Excluded,Campaign,Ad group,Currency code,Impr.,Clicks,Cost,Conversions,Conv. value
dental implant cost,None,Implants,Implant cost,INR,2400,190,"8,550.00",11,"88,000.00"
dentist near me open sunday,None,General,Near me,INR,900,75,"2,625.00",6,"18,000.00"
root canal treatment price,Added,General,Root canal,INR,1300,96,"3,840.00",5,"25,000.00"
free dental checkup camp,None,General,Near me,INR,1800,140,"4,480.00",0,0
dental assistant jobs,None,General,Near me,INR,950,66,"2,310.00",0,0
how to whiten teeth at home,None,Whitening,Whitening,INR,3100,120,"3,600.00",0,0
dental college admission,None,General,Near me,INR,640,41,"1,845.00",0,0
braces for adults,None,Braces,Braces,INR,800,44,"1,980.00",2,"40,000.00"
toothache home remedy,None,General,Root canal,INR,1500,58,"1,740.00",0,0
Total: search terms,,,,,"13,390",830,"30,970.00",24,"171,000.00"
""",
    "meta": """Campaign name,Ad set name,Ad name,Amount spent (INR),Impressions,Frequency,Link clicks,CTR (link click-through rate),Results,Reporting starts,Reporting ends
Implants,Adults 35-60,Before and after,14200,82000,4.6,410,0.50,6,2026-11-01,2026-11-30
Implants,Adults 35-60,Doctor video,9800,51000,2.1,720,1.41,14,2026-11-01,2026-11-30
Whitening,Students,Discount banner,7600,64000,3.4,288,0.45,0,2026-11-01,2026-11-30
General,Families nearby,Sunday hours,5200,30000,1.8,510,1.70,11,2026-11-01,2026-11-30
General,Families nearby,Clinic tour,4100,26000,1.9,230,0.88,3,2026-11-01,2026-11-30
""",
}
