"""Instant website audit for prospects and clients (F101). Uses only the public pages of the site."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

MAX_PAGES = 12
MAX_BYTES = 2_000_000
MAX_REDIRECTS = 5
TIMEOUT = 10.0
USER_AGENT = "MarketingMVP-SiteAudit/1.0"
AI_CRAWLERS = ("GPTBot", "OAI-SearchBot", "ClaudeBot", "PerplexityBot", "Google-Extended")
CATEGORIES = ("Technical", "On-page", "AI readiness", "Trust")


class AuditError(ValueError):
    """The address cannot be audited (bad, private or unreachable)."""


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise AuditError("Enter a website address.")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or "." not in parsed.hostname:
        raise AuditError("Enter a public website address such as example.com.")
    if parsed.username or parsed.password:
        raise AuditError("Remove the user name or password from the address.")
    return raw


def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def _public_address(url: str, resolver: Callable[[str], list[str]]) -> str:
    """Refuse addresses that point inside the server's own network; return one that is safe to connect to."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AuditError("Only http and https addresses can be audited.")
    try:
        addresses = resolver(parsed.hostname)
    except OSError as exc:
        raise AuditError(f"'{parsed.hostname}' could not be found.") from exc
    if not addresses or any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses):
        raise AuditError("That address is not a public website.")
    return min(addresses, key=lambda a: ":" in a)  # IPv4 first


class _Fetcher:
    def __init__(self, client: httpx.Client, resolver: Callable[[str], list[str]]) -> None:
        self.client = client
        self.resolver = resolver

    def get(self, url: str) -> dict[str, Any]:
        """Fetch one address, checking every redirect hop and capping the size."""
        started = time.perf_counter()
        for _ in range(MAX_REDIRECTS + 1):
            address = _public_address(url, self.resolver)
            target = httpx.URL(url)
            # Connect to the address just checked, so a second DNS answer cannot point the request inside.
            with self.client.stream(
                "GET", target.copy_with(host=address),
                headers={"Host": target.netloc.decode("ascii")},
                extensions={"sni_hostname": target.raw_host.decode("ascii")},
            ) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    url = urljoin(url, resp.headers["location"])
                    continue
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body.extend(chunk)
                    if len(body) >= MAX_BYTES:
                        break
                return {
                    "url": url,
                    "status": resp.status_code,
                    "headers": {k.lower(): v for k, v in resp.headers.items()},
                    "text": bytes(body).decode(resp.encoding or "utf-8", errors="replace"),
                    "seconds": time.perf_counter() - started,
                }
        raise AuditError("The website redirects too many times.")

    def try_get(self, url: str) -> dict[str, Any] | None:
        try:
            return self.get(url)
        except (httpx.HTTPError, AuditError):
            return None


def _json_ld_types(soup: BeautifulSoup) -> list[str]:
    types: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            types.extend(kind if isinstance(kind, list) else [kind] if kind else [])
            walk(node.get("@graph"))

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            walk(json.loads(tag.string or ""))
        except (json.JSONDecodeError, TypeError):
            continue
    return [str(t) for t in types]


def _meta(soup: BeautifulSoup, **attrs: str) -> str:
    el = soup.find("meta", attrs={k: re.compile(f"^{re.escape(v)}$", re.I) for k, v in attrs.items()})
    return (el.get("content") or "").strip() if el else ""


def _parse_page(res: dict[str, Any], host: str) -> dict[str, Any]:
    soup = BeautifulSoup(res["text"], "lxml")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    images = soup.find_all("img")
    links, link_text = [], []
    for a in soup.find_all("a", href=True):
        href = urljoin(res["url"], a["href"]).split("#")[0]
        parsed = urlparse(href)
        if parsed.scheme in {"http", "https"} and parsed.netloc.lower() == host:
            links.append(href)
        link_text.append(f"{a.get_text(' ', strip=True)} {a['href']}".lower())
    data = {
        "url": res["url"],
        "title": title,
        "description": _meta(soup, name="description"),
        "h1_count": len(soup.find_all("h1")),
        "canonical": bool(soup.find("link", rel="canonical")),
        "viewport": bool(_meta(soup, name="viewport")),
        "lang": bool(soup.html and soup.html.get("lang")),
        "noindex": "noindex" in f"{_meta(soup, name='robots')} {res['headers'].get('x-robots-tag', '')}".lower(),
        "og": bool(_meta(soup, property="og:title")),
        "images": len(images),
        "images_without_alt": sum(1 for i in images if i.get("alt") is None),
        "schema_types": _json_ld_types(soup),
        "links": list(dict.fromkeys(links)),
        "link_text": " | ".join(link_text),
    }
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    data["words"] = len(soup.get_text(" ", strip=True).split())
    return data


def _check(cid: str, category: str, title: str, status: str, weight: int, detail: str, fix: str = "",
           pages: list[str] | None = None) -> dict[str, Any]:
    return {"id": cid, "category": category, "title": title, "status": status, "weight": weight,
            "detail": detail, "fix": "" if status == "pass" else fix, "pages": (pages or [])[:8]}


def _page_rule(pages: list[dict[str, Any]], cid: str, category: str, title: str, weight: int,
               bad: Callable[[dict[str, Any]], bool], ok_detail: str, bad_detail: str, fix: str) -> dict[str, Any]:
    failing = [p["url"] for p in pages if bad(p)]
    if not failing:
        return _check(cid, category, title, "pass", weight, ok_detail)
    status = "fail" if len(failing) > len(pages) / 2 else "warn"
    return _check(cid, category, title, status, weight,
                  f"{len(failing)} of {len(pages)} pages {bad_detail}", fix, failing)


def _score(checks: list[dict[str, Any]]) -> int | None:
    total = sum(c["weight"] for c in checks)
    if not total:
        return None
    earned = sum(c["weight"] * {"pass": 1.0, "warn": 0.5, "fail": 0.0}[c["status"]] for c in checks)
    return round(100 * earned / total)


def run_audit(raw_url: str, *, transport: httpx.BaseTransport | None = None,
              resolver: Callable[[str], list[str]] = _resolve, max_pages: int = MAX_PAGES) -> dict[str, Any]:
    start = normalize_url(raw_url)
    with httpx.Client(timeout=TIMEOUT, transport=transport, headers={"User-Agent": USER_AGENT}) as client:
        fetcher = _Fetcher(client, resolver)
        try:
            home = fetcher.get(start)
        except httpx.HTTPError as exc:
            raise AuditError(f"The website did not answer: {exc.__class__.__name__}.") from exc
        if home["status"] >= 400:
            raise AuditError(f"The home page answered with error {home['status']}.")
        if "html" not in home["headers"].get("content-type", ""):
            raise AuditError("That address is not a web page.")

        host = urlparse(home["url"]).netloc.lower()
        root = f"{urlparse(home['url']).scheme}://{host}"
        pages = [_parse_page(home, host)]
        broken: list[str] = []
        seen = {start.rstrip("/"), home["url"].rstrip("/")}
        queue = list(pages[0]["links"])
        attempts = 1
        skip = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|zip|mp4|mp3|css|js|xml|json|ico)($|\?)", re.I)
        while queue and attempts < max_pages:
            url = queue.pop(0)
            if url.rstrip("/") in seen or skip.search(url):
                continue
            seen.add(url.rstrip("/"))
            attempts += 1
            res = fetcher.try_get(url)
            if res is None or res["status"] >= 400:
                broken.append(f"{url} ({res['status'] if res else 'no answer'})")
                continue
            if "html" in res["headers"].get("content-type", "") and urlparse(res["url"]).netloc.lower() == host:
                page = _parse_page(res, host)
                pages.append(page)
                queue.extend(page["links"])

        robots = fetcher.try_get(f"{root}/robots.txt")
        robots_text = robots["text"] if robots and robots["status"] == 200 else ""
        if "<html" in robots_text.lower():
            robots_text = ""
        sitemap_urls = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots_text) or [f"{root}/sitemap.xml"]
        sitemap = fetcher.try_get(sitemap_urls[0])
        llms = fetcher.try_get(f"{root}/llms.txt")

    first = pages[0]
    checks: list[dict[str, Any]] = []

    # Technical
    secure = home["url"].startswith("https://")
    checks.append(_check("https", "Technical", "Secure connection (HTTPS)", "pass" if secure else "fail", 10,
                         "The site is served over HTTPS." if secure else "The site is served without encryption.",
                         "Install a certificate and redirect all traffic to HTTPS."))
    checks.append(_check("broken", "Technical", "Broken internal links",
                         "pass" if not broken else ("warn" if len(broken) < 3 else "fail"), 8,
                         "No broken links among the pages checked." if not broken else f"{len(broken)} internal link(s) returned an error.",
                         "Fix or redirect the broken links.", broken))
    secs = home["seconds"]
    checks.append(_check("response", "Technical", "Server response time",
                         "pass" if secs < 1.0 else ("warn" if secs < 2.5 else "fail"), 5,
                         f"The home page arrived in {secs:.1f} s from this server (not a full page-speed test).",
                         "Enable caching or a CDN."))
    checks.append(_check("robots", "Technical", "robots.txt", "pass" if robots_text else "warn", 3,
                         "Found." if robots_text else "No robots.txt file.", "Publish a robots.txt that points to the sitemap."))
    has_sitemap = bool(sitemap and sitemap["status"] == 200 and ("<urlset" in sitemap["text"] or "<sitemapindex" in sitemap["text"]))
    checks.append(_check("sitemap", "Technical", "XML sitemap", "pass" if has_sitemap else "fail", 6,
                         "Found." if has_sitemap else "No XML sitemap found.",
                         "Publish sitemap.xml and submit it in Google Search Console."))
    checks.append(_check("indexable", "Technical", "Home page can be indexed", "fail" if first["noindex"] else "pass", 10,
                         "Home page is marked 'noindex', so search engines will drop it." if first["noindex"] else "No 'noindex' instruction.",
                         "Remove the noindex instruction."))
    checks.append(_page_rule(pages, "viewport", "Technical", "Mobile viewport", 6, lambda p: not p["viewport"],
                             "All pages set a mobile viewport.", "have no mobile viewport.", "Add a viewport meta tag."))
    checks.append(_page_rule(pages, "canonical", "Technical", "Canonical tags", 3, lambda p: not p["canonical"],
                             "All pages declare a canonical address.", "have no canonical tag.", "Add rel=canonical to each page."))

    # On-page
    checks.append(_page_rule(pages, "title", "On-page", "Page titles (30 to 60 characters)", 9,
                             lambda p: not 30 <= len(p["title"]) <= 60, "All titles are a good length.",
                             "have a missing, short or long title.", "Write a unique title of 30 to 60 characters."))
    checks.append(_page_rule(pages, "description", "On-page", "Meta descriptions (70 to 160 characters)", 7,
                             lambda p: not 70 <= len(p["description"]) <= 160, "All descriptions are a good length.",
                             "have a missing, short or long description.", "Write a description of 70 to 160 characters."))
    titles: dict[str, list[str]] = {}
    for p in pages:
        if p["title"]:
            titles.setdefault(p["title"].lower(), []).append(p["url"])
    dupes = [u for group in titles.values() if len(group) > 1 for u in group]
    checks.append(_check("duplicate_title", "On-page", "Duplicate titles", "warn" if dupes else "pass", 5,
                         f"{len(dupes)} pages share a title with another page." if dupes else "Every checked page has its own title.",
                         "Give each page a distinct title.", dupes))
    checks.append(_page_rule(pages, "h1", "On-page", "One main heading (H1)", 5, lambda p: p["h1_count"] != 1,
                             "Every page has exactly one H1.", "have no H1 or several.", "Use exactly one H1 per page."))
    missing_alt = sum(p["images_without_alt"] for p in pages)
    total_images = sum(p["images"] for p in pages)
    ratio = missing_alt / total_images if total_images else 0
    checks.append(_check("alt", "On-page", "Image descriptions (alt text)",
                         "pass" if ratio <= 0.1 else ("warn" if ratio <= 0.4 else "fail"), 4,
                         f"{missing_alt} of {total_images} images have no alt attribute.", "Describe each meaningful image.",
                         [p["url"] for p in pages if p["images_without_alt"]]))
    checks.append(_page_rule(pages, "thin", "On-page", "Enough text on each page", 5, lambda p: p["words"] < 250,
                             "Pages have at least 250 words.", "have fewer than 250 words.", "Expand thin pages or merge them."))
    checks.append(_page_rule(pages, "social", "On-page", "Social sharing tags", 2, lambda p: not p["og"],
                             "Sharing tags are present.", "have no Open Graph title.", "Add Open Graph tags."))

    # AI readiness
    blocked: list[str] = []
    if robots_text:
        parser = RobotFileParser()
        parser.parse(robots_text.splitlines())
        blocked = [bot for bot in AI_CRAWLERS if not parser.can_fetch(bot, f"{root}/")]
    checks.append(_check("ai_crawlers", "AI readiness", "AI crawlers allowed",
                         "pass" if not blocked else ("warn" if len(blocked) < 3 else "fail"), 9,
                         "robots.txt does not block the main AI crawlers." if not blocked else f"robots.txt blocks: {', '.join(blocked)}.",
                         "Allow these crawlers if the business wants to appear in AI answers."))
    readable = first["words"] >= 150
    checks.append(_check("no_js", "AI readiness", "Readable without JavaScript", "pass" if readable else "fail", 8,
                         f"The raw home page holds {first['words']} words.",
                         "Render the main content on the server; many AI crawlers do not run JavaScript."))
    types = sorted({t for p in pages for t in p["schema_types"]})
    checks.append(_check("schema", "AI readiness", "Structured data", "pass" if types else "fail", 8,
                         f"Found: {', '.join(types[:8])}." if types else "No JSON-LD structured data found.",
                         "Add Organization, Product, Article or FAQ schema."))
    org = any(t in {"Organization", "LocalBusiness", "Corporation", "ProfessionalService", "Store"} for t in types)
    checks.append(_check("org_schema", "AI readiness", "Business identity markup", "pass" if org else "warn", 4,
                         "The business is described in structured data." if org else "No Organization or LocalBusiness markup.",
                         "Add Organization markup with name, logo and contact details."))
    has_llms = bool(llms and llms["status"] == 200 and llms["text"].strip() and "<html" not in llms["text"][:500].lower())
    checks.append(_check("llms", "AI readiness", "llms.txt summary file", "pass" if has_llms else "warn", 3,
                         "Found." if has_llms else "No /llms.txt. It is an emerging convention, not a ranking rule.",
                         "Publish a short llms.txt describing the business and key pages."))

    # Trust
    headers = home["headers"]
    missing = [n for n, h in (("HSTS", "strict-transport-security"), ("X-Content-Type-Options", "x-content-type-options"))
               if h not in headers]
    checks.append(_check("headers", "Trust", "Security headers", "pass" if not missing else "warn", 3,
                         "Basic security headers are set." if not missing else f"Missing: {', '.join(missing)}.",
                         "Set these response headers on the web server."))
    all_links = " | ".join(p["link_text"] for p in pages)
    for cid, label, pattern, weight in (("contact", "Contact page or details", r"contact|mailto:|tel:", 5),
                                        ("privacy", "Privacy policy", r"privacy", 5)):
        found = bool(re.search(pattern, all_links))
        checks.append(_check(cid, "Trust", label, "pass" if found else "warn", weight,
                             "Linked from the site." if found else "No link found on the pages checked.",
                             f"Add a visible {label.lower()} link."))
    checks.append(_check("lang", "Trust", "Page language declared", "pass" if first["lang"] else "warn", 2,
                         "Declared." if first["lang"] else "The html tag has no lang attribute.", "Add a lang attribute."))

    rank = {"fail": 0, "warn": 1}
    priorities = sorted((c for c in checks if c["status"] != "pass"), key=lambda c: (rank[c["status"]], -c["weight"]))
    return {
        "url": home["url"],
        "domain": host.removeprefix("www."),
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "score": _score(checks),
        "category_scores": {cat: _score([c for c in checks if c["category"] == cat]) for cat in CATEGORIES},
        "counts": {s: sum(1 for c in checks if c["status"] == s) for s in ("pass", "warn", "fail")},
        "pages_checked": [p["url"] for p in pages],
        "priorities": [c["id"] for c in priorities[:5]],
        "checks": checks,
        "not_measured": "Search rankings, traffic, backlinks and full page-speed are not measured by this audit.",
    }
