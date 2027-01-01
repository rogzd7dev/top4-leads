#!/usr/bin/env python3
"""Top 4 lead cleaning and verification script (minimal local edition).

Input: a raw lead list (CSV or JSON) with fields:
  name / track / round / website / public X / public Telegram / funding source URL
  (the accepted field names are listed in FIELD_ALIASES; missing fields tolerated).

It does exactly four things: public HTTP liveness checks, extraction of public
contact points from official websites, de-duplication, and L1/L2/L3 grading with
export. Hard boundaries: zero paid APIs, zero third-party dependencies (pure
standard library); it only visits URLs given in the list, plus same-domain
contact-page links appearing directly in a homepage's HTML (one level deep);
no logins, no anti-bot evasion, no off-list crawling; serial requests with a
polite delay, and an honestly identifying user agent.

Grading rules:
  L1 website HTTP 200 + a reachable public funding source + token issuance
     status (marked when determinable, otherwise "unverified")
  L2 public activity evidence within the last 7 days: only structured dates
     verifiable from public pages count as a pass; when no verifiable date is
     found the result is always "unverified - manual review", never a guess
  L3 public, compliant BD contact entry points: mailto / contact-page / X /
     Telegram links on public website pages, or public X/TG links given in
     the list that pass liveness checks

Three revisions:
  1. URL fields (funding source / public X / public TG) may contain multiple
     URLs; they are split on the full-width semicolon, the half-width ";"
     and whitespace, and each URL is checked and traced individually; if any
     funding source is reachable, L1 counts it as reachable.
  2. Strict domain validation for X contact links: the host must equal
     x.com/twitter.com or be a subdomain of them; a mere substring match
     (such as seturionx.com) does not count.
  3. Dead-link tiering: only certain death (HTTP 404/410, DNS still failing
     after retries, syntactically invalid address) is graded D; HTTP 403 and
     network transport errors (timeouts, IncompleteRead, tunnel errors, ...)
     are recorded as "blocked/unverified", never as dead links.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

# ---------------- Constants (grading rules are fixed here; change this block and the README together) ----------------

PASS = "Pass"
UNVERIFIED = "Unverified"
FAIL = "Fail"

L2_WINDOW_DAYS = 7               # L2: public activity within the last 7 days
L2_UNVERIFIED_LABEL = "Unverified - pending manual review"

DEFAULT_DELAY_SEC = 1.0          # Polite delay between requests
DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_RETRIES = 2              # Max retries per URL (excluding the first attempt)
MAX_BODY_BYTES = 512 * 1024      # Read at most 512KB per page
MAX_CONTACT_PAGES = 2            # Max contact pages followed per website
USER_AGENT = "Top4LeadChecker/0.1 (public-web-check; no-login; contact: none)"

FREE_PACK_SIZE = 10              # Free sample pack size
PAID_PACK_SIZE = 40              # Paid pack size

# Multi-URL field separators: full-width semicolon, half-width semicolon, whitespace
URL_SPLIT_RE = re.compile("[" + "\N{FULLWIDTH SEMICOLON}" + r";\s]+")

# Website fetch tiering: only 'certain death' is graded D
SITE_OK = "ok"                   # Reachable (2xx)
SITE_DEAD = "dead"               # Certainly dead: HTTP 404/410, DNS still failing after retries, syntactically invalid address
SITE_BLOCKED = "blocked"         # Blocked/unverified: HTTP 403, timeouts, transport errors, other unsuccessful statuses
SITE_MISSING = "missing"         # Website field missing
DEAD_HTTP_STATUSES = frozenset({404, 410})
DEAD_ERROR_KINDS = frozenset({"dns_failure", "invalid_url"})

# Strict X domain rule: host must equal the domain or be a subdomain of it
X_HOST_SUFFIXES = ("x.com", "twitter.com")
TG_HOST_SUFFIXES = ("t.me", "telegram.me")
# First path segments that are share buttons or site pages, not an account
NOT_AN_ACCOUNT = frozenset({"", "intent", "share", "home", "search", "hashtag",
                            "i", "login", "signup", "explore", "settings",
                            "tos", "privacy", "about"})

GRADE_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3}

# Token issuance evidence: contract addresses, major market/DEX site links, $TICKER forms (must co-occur with a token context)
CONTRACT_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-zA-Z])")  # not a 64-digit hash
TOKEN_LINK_HINTS = ("coinmarketcap.com", "coingecko.com", "dexscreener.com",
                    "uniswap.org", "app.uniswap.org", "pancakeswap.finance",
                    "raydium.io", "jup.ag", "geckoterminal.com")
TOKEN_TEXT_RE = re.compile(r"contract address|token address|\bca:")
NO_TOKEN_HINTS = ("no token yet", "no official token", "token not launched",
                  "token not yet issued", "token not issued yet", "no official token")

CONTACT_PATH_HINTS = ("/contact", "contact-us", "/about", "/team", "/support")

# Input field aliases (lowercase matching)
FIELD_ALIASES = {
    "name": ("Project Name", "name", "project", "Project", "project_name"),
    "track": ("Track", "track", "sector", "category", "Category", "Track Primary Category"),
    "round": ("Round", "round", "stage", "Funding Round"),
    "website": ("Website", "website", "url", "site", "Website Link"),
    "x_url": ("Public X", "x", "twitter", "x_url", "twitter_url", "Public X"),
    "tg_url": ("Public TG", "tg", "telegram", "tg_url", "telegram_url", "Public TG"),
    "funding_url": ("Funding Source Link", "Funding Source Primary Link", "Funding Source Supplementary Link",
                    "funding", "funding_url", "funding_source",
                    "Funding Source", "raises", "Funding Link"),
}


# ---------------- Data structures ----------------

@dataclass
class FetchResult:
    url: str
    ok: bool = False
    status: int | None = None        # Final HTTP status code; None = no response received
    final_url: str = ""
    body: str = ""
    error: str = ""                  # timeout/dns/invalid_url/http_xxx etc.


@dataclass
class Lead:
    row_no: int
    name: str = ""
    track: str = ""
    round: str = ""
    website: str = ""
    x_url: str = ""
    tg_url: str = ""
    funding_url: str = ""
    merged_rows: list[int] = field(default_factory=list)  # Original row numbers merged into this row (de-dup trace)


@dataclass
class CheckedLead:
    lead: Lead
    fetched_at: str = ""
    site: FetchResult | None = None
    site_class: str = SITE_MISSING   # ok / dead / blocked / missing (tiering)
    funding_results: list[FetchResult] = field(default_factory=list)
    x_results: list[FetchResult] = field(default_factory=list)
    tg_results: list[FetchResult] = field(default_factory=list)
    contacts: list[dict] = field(default_factory=list)  # {type, value, source_url}
    token_status: str = UNVERIFIED   # Token issued / signs of no token / unverified
    token_evidence: str = ""
    l1: str = UNVERIFIED
    l1_note: str = ""
    l2: str = L2_UNVERIFIED_LABEL
    l2_note: str = ""
    l3: str = UNVERIFIED
    l3_note: str = ""
    grade: str = "C"
    # M3 cross-check columns: filled by enrich.make_enricher; trace only, never change grades;
    # keep the default 'unverified' when the cross-check did not run
    defillama_status: str = UNVERIFIED
    defillama_detail: str = ""
    github_repo: str = ""
    github_commits_7d: str = ""
    github_status: str = UNVERIFIED
    github_detail: str = ""
    page_links: list[str] = field(default_factory=list)  # All links from homepage + contact pages (for GitHub extraction)


# ---------------- HTTP fetching (serial, bounded retries, honest UA) ----------------

class Fetcher:
    def __init__(self, delay: float = DEFAULT_DELAY_SEC,
                 timeout: float = DEFAULT_TIMEOUT_SEC,
                 retries: int = DEFAULT_RETRIES):
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self._last_ts = 0.0

    def _polite_wait(self):
        if self.delay <= 0:
            return
        wait = self.delay - (time.monotonic() - self._last_ts)
        if wait > 0:
            time.sleep(wait)

    def fetch(self, url: str) -> FetchResult:
        url = (url or "").strip()
        if not url:
            return FetchResult(url=url, error="empty_url")
        if "://" not in url:
            url = "https://" + url
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            return FetchResult(url=url, error="invalid_url")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return FetchResult(url=url, error="invalid_url")
        last_err = ""
        for attempt in range(self.retries + 1):
            self._polite_wait()
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read(MAX_BODY_BYTES)
                    self._last_ts = time.monotonic()
                    body = raw.decode("utf-8", errors="replace")
                    return FetchResult(url=url, ok=200 <= resp.status < 300,
                                       status=resp.status,
                                       final_url=resp.geturl(), body=body)
            except urllib.error.HTTPError as e:  # 4xx/5xx: a response exists; do not retry 4xx
                self._last_ts = time.monotonic()
                if e.code < 500 or attempt == self.retries:
                    return FetchResult(url=url, ok=False, status=e.code,
                                       final_url=e.geturl() if hasattr(e, "geturl") else url,
                                       error=f"http_{e.code}")
                last_err = f"http_{e.code}"
            except urllib.error.URLError as e:
                self._last_ts = time.monotonic()
                if isinstance(e.reason, socket.gaierror) \
                        and e.reason.errno == socket.EAI_AGAIN:
                    last_err = "dns_temporary"    # The resolver did not answer: says nothing about the site
                elif isinstance(e.reason, socket.gaierror):
                    last_err = "dns_failure"      # DNS resolution failure (returned only after retries are exhausted)
                else:
                    last_err = f"urlerror:{e.reason}"
            except TimeoutError:
                self._last_ts = time.monotonic()
                last_err = "timeout"
            except Exception as e:  # Malformed URL etc.: tolerate, do not crash
                self._last_ts = time.monotonic()
                if isinstance(e, http.client.IncompleteRead):
                    last_err = "incomplete_read"   # Truncated transfer: counts as blocked/unverified
                elif isinstance(e, http.client.RemoteDisconnected):
                    last_err = "remote_disconnected"
                else:
                    last_err = f"error:{type(e).__name__}"
            if attempt < self.retries:
                time.sleep(min(2.0, 0.5 * (attempt + 1)))
        return FetchResult(url=url, error=last_err or "unknown")


# ---------------- URL splitting and fetch tiering ----------------

def split_urls(field_value: str) -> list[str]:
    """Split a multi-URL field on the full-width semicolon, the half-width ";"
    and whitespace; drop empties, de-duplicate, preserve order."""
    out: list[str] = []
    seen: set[str] = set()
    for part in URL_SPLIT_RE.split(field_value or ""):
        part = part.strip()
        if part and part.lower() not in seen:
            seen.add(part.lower())
            out.append(part)
    return out


def classify_fetch(r: FetchResult | None) -> str:
    """Tiering of a single fetch result:
    ok = reachable (2xx); dead = certainly dead (HTTP 404/410, DNS still
    failing after retries, syntactically invalid address);
    blocked = blocked/unverified (HTTP 403, timeouts, IncompleteRead and
    other transport errors, plus any other unsuccessful status).
    A result of None (not fetched) is treated as blocked."""
    if r is None:
        return SITE_BLOCKED
    if r.ok:
        return SITE_OK
    if r.status in DEAD_HTTP_STATUSES:
        return SITE_DEAD
    if r.error in DEAD_ERROR_KINDS:
        return SITE_DEAD
    return SITE_BLOCKED


# ---------------- HTML parsing: contact points, structured dates ----------------

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.time_datetimes: list[str] = []
        self.meta_dates: list[str] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "a" and d.get("href"):
            self.links.append(d["href"].strip())
        if tag == "time" and d.get("datetime"):
            self.time_datetimes.append(d["datetime"].strip())
        if tag == "meta":
            prop = (d.get("property") or d.get("name") or "").lower()
            if prop in ("article:published_time", "article:modified_time",
                        "og:updated_time", "date", "datepublished"):
                if d.get("content"):
                    self.meta_dates.append(d["content"].strip())

    def handle_data(self, data):
        if data and data.strip():
            self.text_chunks.append(data)


def parse_page(body: str) -> PageParser:
    """Parse a page; markup the standard parser refuses ends the parse early
    and what was found before it is kept."""
    parser = PageParser()
    try:
        parser.feed(body)
    except (AssertionError, NotImplementedError, ValueError):
        pass
    return parser


JSONLD_DATE_RE = re.compile(r'"date(?:Published|Modified)"\s*:\s*"([^"]+)"')
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?")


def parse_any_date(s: str) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    m = ISO_DATE_RE.search(s)
    if not m:
        return None
    txt = m.group(0).replace(" ", "T")
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def extract_page_dates(html: str, parser: PageParser) -> list[datetime]:
    dates: list[datetime] = []
    for s in parser.time_datetimes + parser.meta_dates:
        dt = parse_any_date(s)
        if dt:
            dates.append(dt)
    for m in JSONLD_DATE_RE.findall(html or ""):
        dt = parse_any_date(m)
        if dt:
            dates.append(dt)
    return dates


def _split_link(u: str):
    """Parsed URL, or None when it is not a usable address."""
    try:
        return urllib.parse.urlparse(u if "://" in u else "https://" + u)
    except ValueError:
        return None


def _is_account_link(u: str, suffixes: tuple) -> bool:
    """The host must equal one of suffixes or be a subdomain of it (a mere
    substring match such as seturionx.com or x.com.evil.example does not
    count), and the path must name an account, not a share button."""
    parsed = _split_link(u)
    if parsed is None or parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower().split("@")[-1].split(":")[0]
    return (any(host == h or host.endswith("." + h) for h in suffixes)
            and parsed.path.strip("/").split("/")[0].lower() not in NOT_AN_ACCOUNT)


def is_x_link(u: str) -> bool:
    return _is_account_link(u, X_HOST_SUFFIXES)


def is_tg_link(u: str) -> bool:
    return _is_account_link(u, TG_HOST_SUFFIXES)


def extract_contacts(parser: PageParser, page_url: str) -> tuple[list[dict], list[str]]:
    """Return (list of contact points, list of same-domain contact-page URLs to follow up)."""
    contacts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    followups: list[str] = []
    site_host = urllib.parse.urlparse(page_url).netloc.lower()

    def add(ctype: str, value: str):
        key = (ctype, value.lower())
        if key not in seen:
            seen.add(key)
            contacts.append({"type": ctype, "value": value, "source_url": page_url})

    for href in parser.links:
        low = href.lower()
        if low.startswith("mailto:"):
            addr = href[7:].split("?")[0].strip()
            if addr and "@" in addr:
                add("email", addr)
            continue
        try:
            abs_url = urllib.parse.urljoin(page_url, href)
            parsed = urllib.parse.urlparse(abs_url)
        except ValueError:
            continue  # an unusable link on the page
        if is_x_link(abs_url):
            add("x", abs_url)
        elif is_tg_link(abs_url):
            add("telegram", abs_url)
        else:
            host = parsed.netloc.lower()
            path = parsed.path.lower()
            if host == site_host and any(h in path for h in CONTACT_PATH_HINTS):
                if abs_url.rstrip("/") != page_url.rstrip("/"):
                    followups.append(abs_url)
    return contacts, followups[:MAX_CONTACT_PAGES]


def detect_token(html_text: str, parser: PageParser) -> tuple[str, str]:
    """Token issuance judgement: conclude only on strong evidence, otherwise
    unverified. Return (status, evidence note)."""
    text = " ".join(parser.text_chunks)
    low = text.lower()
    m = CONTRACT_RE.search(html_text or "")
    if m:
        return "Token issued", f"Website page contains a contract-address-shaped string {m.group(0)[:10]}..."
    for href in parser.links:
        abs_low = href.lower()
        if any(h in abs_low for h in TOKEN_LINK_HINTS):
            return "Token issued", f"Website contains market/DEX link {href}"
    for hint in NO_TOKEN_HINTS:
        if hint in low:
            return "Signs of no token yet", f"Website text contains '{hint}'"
    if TOKEN_TEXT_RE.search(low) and "token" in low:
        return "Token issued", "Website text shows a contract/token address context"
    return UNVERIFIED, ""


# ---------------- Input and de-duplication ----------------

def normalize_row(raw: dict, row_no: int) -> Lead:
    lowered = {(k or "").strip().lower(): (v if v is not None else "") for k, v in raw.items()}
    lead = Lead(row_no=row_no)
    for field_name, aliases in FIELD_ALIASES.items():
        if field_name == "funding_url":
            # The funding source may span several columns (primary/supplementary): take the union, join with the full-width semicolon,
            # then check each URL individually and trace each one
            vals = []
            for alias in aliases:
                val = lowered.get(alias.lower())
                if val is not None and str(val).strip():
                    vals.append(str(val).strip())
            if vals:
                lead.funding_url = "\N{FULLWIDTH SEMICOLON}".join(vals)
            continue
        for alias in aliases:
            val = lowered.get(alias.lower())
            if val is not None and str(val).strip():
                setattr(lead, field_name, str(val).strip())
                break
    return lead


def load_leads(path: str) -> list[Lead]:
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        rows = data.get("leads") if isinstance(data, dict) else data
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("JSON input must be an array of objects or {\"leads\": [...]}")
    else:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    leads = [normalize_row(r, i + 1) for i, r in enumerate(rows)]
    if leads and not any(lead.name or lead.website for lead in leads):
        raise ValueError("no row has a project name or website under a recognized field name")
    return leads


def domain_of(url: str) -> str:
    parsed = _split_link(url)
    host = parsed.netloc.lower() if parsed else url.strip().lower()
    return host[4:] if host.startswith("www.") else host


def name_key(name: str) -> str:
    return re.sub("[^a-z0-9" + chr(0x4E00) + "-" + chr(0x9FFF) + "]+", "", (name or "").lower())


def completeness(lead: Lead) -> int:
    return sum(1 for v in (lead.name, lead.track, lead.round, lead.website,
                           lead.x_url, lead.tg_url, lead.funding_url) if v)


def dedupe(leads: list[Lead]) -> list[Lead]:
    groups: dict[tuple[str, str], Lead] = {}
    order: list[tuple[str, str]] = []
    for lead in leads:
        key = (domain_of(lead.website) if lead.website else "", name_key(lead.name))
        if key == ("", ""):
            key = ("__row__", str(lead.row_no))  # Rows with neither name nor website are not merged
        if key not in groups:
            groups[key] = lead
            order.append(key)
        else:
            keep = groups[key]
            drop = lead
            if completeness(lead) > completeness(keep):
                keep, drop = lead, keep
                groups[key] = keep
            keep.merged_rows += [drop.row_no, *drop.merged_rows]
            for f in ("track", "round", "website", "x_url", "tg_url", "funding_url"):
                if not getattr(keep, f) and getattr(drop, f):
                    setattr(keep, f, getattr(drop, f))
    return [groups[k] for k in order]


# ---------------- Liveness checks and grading ----------------

def check_lead(lead: Lead, fetcher: Fetcher, now: datetime) -> CheckedLead:
    out = CheckedLead(lead=lead, fetched_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    parsers: list[tuple[str, PageParser, str]] = []  # (url, parser, html)

    # Website liveness (single URL) + tiering
    if lead.website:
        out.site = fetcher.fetch(lead.website)
    out.site_class = SITE_MISSING if not lead.website else classify_fetch(out.site)
    # Funding source / list-provided X/TG: split multi-URL values, check each, trace each
    x_urls = split_urls(lead.x_url)
    tg_urls = split_urls(lead.tg_url)
    out.funding_results = [fetcher.fetch(u) for u in split_urls(lead.funding_url)]
    out.x_results = [fetcher.fetch(u) for u in x_urls]
    out.tg_results = [fetcher.fetch(u) for u in tg_urls]

    # Website page parsing: contact points, token issuance, dates
    all_dates: list[tuple[datetime, str]] = []
    if out.site and out.site.ok and out.site.body:
        parser = parse_page(out.site.body)
        parsers.append((out.site.final_url, parser, out.site.body))
        contacts, followups = extract_contacts(parser, out.site.final_url)
        out.contacts.extend(contacts)
        # Follow same-domain contact pages linked directly from the homepage (one level)
        for f_url in followups:
            sub = fetcher.fetch(f_url)
            if sub.ok and sub.body:
                p2 = parse_page(sub.body)
                parsers.append((sub.final_url, p2, sub.body))
                c2, _ = extract_contacts(p2, sub.final_url)
                out.contacts.extend(c2)
        # Token issuance judgement (homepage)
        out.token_status, out.token_evidence = detect_token(out.site.body, parser)
    # M3: keep all links of parsed pages so enrich can extract GitHub repos (no extra fetching)
    for _url, _parser, _html in parsers:
        out.page_links.extend(_parser.links)

    # X/TG page dates (only count when a public page provides them; check each URL)
    for chk in out.x_results + out.tg_results:
        if chk.ok and chk.body:
            p = parse_page(chk.body)
            for dt in extract_page_dates(chk.body, p):
                all_dates.append((dt, chk.final_url))
    for url, parser, html in parsers:
        for dt in extract_page_dates(html, parser):
            all_dates.append((dt, url))

    # ---- L1 (website tiering as above; any reachable funding source counts as reachable, each traced) ----
    if not lead.website:
        out.l1, out.l1_note = UNVERIFIED, "Website field missing"
    elif out.site_class == SITE_DEAD:
        detail = out.site.error or f"http_{out.site.status}"
        out.l1, out.l1_note = FAIL, f"Website confirmed unreachable ({detail})"
    elif out.site_class == SITE_BLOCKED:
        detail = out.site.error or f"http_{out.site.status}"
        out.l1, out.l1_note = UNVERIFIED, f"Website blocked/Unverified ({detail}); not judged a dead link"
    else:
        trace = "\N{FULLWIDTH SEMICOLON}".join(f"{r.url}->{status_str(r)}" for r in out.funding_results)
        if not out.funding_results:
            out.l1, out.l1_note = UNVERIFIED, "Website 200, but the funding source link is missing"
        elif any(r.ok for r in out.funding_results):
            out.l1, out.l1_note = PASS, \
                f"Website 200 + at least one funding source reachable (checked one by one: {trace})\N{FULLWIDTH SEMICOLON}Token: {out.token_status}"
        else:
            out.l1, out.l1_note = UNVERIFIED, \
                f"Website 200, but all funding sources were unreachable when checked one by one ({trace})"

    # ---- L2 (last 7 days; conclude only when a structured date is verifiable) ----
    past_dates = [d for d in all_dates if d[0] <= now]  # An announced future event is not activity
    if past_dates:
        newest, src = max(past_dates, key=lambda t: t[0])
        age = now - newest
        if age <= timedelta(days=L2_WINDOW_DAYS):
            out.l2 = PASS
            out.l2_note = f"Structured date on public page {newest.date().isoformat()} ({src})"
        else:
            out.l2 = FAIL
            out.l2_note = f"Latest verifiable public date {newest.date().isoformat()}, over {L2_WINDOW_DAYS}  days ({src})"
    elif all_dates:
        out.l2_note = "The public page date is later than the fetch time and is not trusted"
    else:
        out.l2_note = "No verifiable structured date was obtained from the public page; manual check of X/TG the last  7 days of activity"

    # ---- L3 ----
    contact_values = {(c["type"], c["value"].lower()) for c in out.contacts}
    # List-provided X/TG links that pass liveness also count as public BD entry points (source marked; multi-URL values paired one by one)
    for url, res in zip(x_urls, out.x_results):
        if res.ok and ("x", url.lower()) not in contact_values:
            out.contacts.append({"type": "x", "value": url,
                                 "source_url": "Provided in the list - liveness verified"})
            contact_values.add(("x", url.lower()))
    for url, res in zip(tg_urls, out.tg_results):
        if res.ok and ("telegram", url.lower()) not in contact_values:
            out.contacts.append({"type": "telegram", "value": url,
                                 "source_url": "Provided in the list - liveness verified"})
            contact_values.add(("telegram", url.lower()))
    if out.contacts:
        out.l3 = PASS
        out.l3_note = f"{len(out.contacts)} public contact point(s)"
    else:
        out.l3, out.l3_note = FAIL, "Neither the website public pages nor the list yielded a public contact point"

    out.grade = overall_grade(out.l1, out.l2, out.l3)
    return out


def overall_grade(l1: str, l2: str, l3: str) -> str:
    """Overall grading rules (as constants): D is only for certain website
    death - check_lead guarantees that L1 "fail" appears only when
    site_class == dead (403/transport errors go to unverified, never D);
    A requires L1+L3 pass and L2 pass; B is L1+L3 pass with L2 not passed;
    everything else (including missing website, blocked/unverified,
    unverified funding, L3 fail) is C."""
    if l1 == FAIL:
        return "D"
    if l1 == PASS and l3 == PASS:
        return "A" if l2 == PASS else "B"
    return "C"


# ---------------- Export ----------------

CSV_FIELDS = ["grade", "name", "track", "round", "website", "site_status",
              "site_class", "site_final_url", "funding_url", "funding_status",
              "x_url", "x_status", "tg_url", "tg_status", "token_status",
              "token_evidence", "contacts", "l1", "l1_note", "l2", "l2_note",
              "l3", "l3_note", "fetched_at", "merged_rows",
              "defillama_status", "defillama_detail", "github_repo",
              "github_commits_7d", "github_status", "github_detail"]


def status_str(r: FetchResult | None) -> str:
    if r is None:
        return ""
    if r.status is not None:
        return str(r.status)
    return r.error or ""


def trace_str(results: list[FetchResult]) -> str:
    """Multi-URL liveness trace: write "URL -> status" per URL, joined by |."""
    return " | ".join(f"{r.url} -> {status_str(r)}" for r in results)


def row_of(c: CheckedLead) -> dict:
    lead = c.lead
    return {
        "grade": c.grade,
        "name": lead.name,
        "track": lead.track,
        "round": lead.round,
        "website": lead.website,
        "site_status": status_str(c.site),
        "site_class": c.site_class,
        "site_final_url": c.site.final_url if c.site else "",
        "funding_url": lead.funding_url,
        "funding_status": trace_str(c.funding_results),
        "x_url": lead.x_url,
        "x_status": trace_str(c.x_results),
        "tg_url": lead.tg_url,
        "tg_status": trace_str(c.tg_results),
        "token_status": c.token_status,
        "token_evidence": c.token_evidence,
        "contacts": "; ".join(dict.fromkeys(
            f"{x['type']}:{x['value']}" for x in c.contacts)),  # Preserve order while de-duplicating
        "l1": c.l1, "l1_note": c.l1_note,
        "l2": c.l2, "l2_note": c.l2_note,
        "l3": c.l3, "l3_note": c.l3_note,
        "fetched_at": c.fetched_at,
        "merged_rows": ",".join(str(n) for n in lead.merged_rows),
        "defillama_status": c.defillama_status,
        "defillama_detail": c.defillama_detail,
        "github_repo": c.github_repo,
        "github_commits_7d": c.github_commits_7d,
        "github_status": c.github_status,
        "github_detail": c.github_detail,
    }


def sort_key(c: CheckedLead):
    return (GRADE_ORDER[c.grade], -len(c.contacts), name_key(c.lead.name))


def _plain_cell(value):
    """Spreadsheets run cells that start like this as formulas; a leading
    apostrophe makes them plain text."""
    if isinstance(value, str) and len(value) > 1 and value[0] in "=+-@\t\r":
        return "'" + value
    return value


def write_csv(path: str, rows: list[dict]):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: _plain_cell(v) for k, v in r.items()})


def write_markdown(path: str, checked: list[CheckedLead], generated_at: str):
    lines = ["# Top 4 Lead cleaning results (L1/L2/L3 grades)", "",
             f"Generated at (UTC): {generated_at} total {len(checked)} leads (after de-duplication)", ""]
    by_grade: dict[str, list[CheckedLead]] = {}
    for c in checked:
        by_grade.setdefault(c.grade, []).append(c)
    titles = {"A": "A grade (L1+L3 pass, L2 the last  7 days of activity, verified)",
              "B": "B grade (L1+L3 pass, L2 unverified or outside the window)",
              "C": "C grade (partly unverified, blocked and unverified, or no public contact point)",
              "D": "D grade (website confirmed dead link, excluded)"}
    for grade in ("A", "B", "C", "D"):
        group = by_grade.get(grade)
        if not group:
            continue
        lines.append(f"## {titles[grade]} ({len(group)} rows)")
        lines.append("")
        for c in group:
            lead = c.lead
            dead = " [dead link]" if grade == "D" else ""
            lines.append(f"### {lead.name or '(unnamed)'}{dead}")
            lines.append(f"- Track/Round: {lead.track or '-'} / {lead.round or '-'}")
            lines.append(f"- Website: {lead.website or '-'}(status {status_str(c.site) or '-'}, tier {c.site_class})")
            if c.funding_results:
                ftrace = "\N{FULLWIDTH SEMICOLON}".join(f"{r.url} ({status_str(r)})" for r in c.funding_results)
                lines.append(f"- Funding sources (each liveness-checked): {ftrace}")
            else:
                lines.append("- Funding sources: - (missing)")
            lines.append(f"- X: {lead.x_url or '-'}(each liveness-checked:  {trace_str(c.x_results) or '-'}) TG: {lead.tg_url or '-'}(each liveness-checked:  {trace_str(c.tg_results) or '-'})")
            lines.append(f"- Token: {c.token_status}" + (f" ({c.token_evidence})" if c.token_evidence else ""))
            if c.contacts:
                cs = "\N{FULLWIDTH SEMICOLON}".join(f"{x['type']}: {x['value']}(source {x['source_url']})" for x in c.contacts)
                lines.append(f"- Public contact points: {cs}")
            else:
                lines.append("- Public contact points: none")
            lines.append(f"- L1: {c.l1} ({c.l1_note})")
            lines.append(f"- L2: {c.l2} ({c.l2_note})")
            lines.append(f"- L3: {c.l3} ({c.l3_note})")
            lines.append(f"- DefiLlama Cross-check: {c.defillama_status}"
                         + (f" ({c.defillama_detail})" if c.defillama_detail else ""))
            lines.append(f"- GitHub the last  7  days of commits: {c.github_status}"
                         + (f"(repo {c.github_repo}, commits {c.github_commits_7d})"
                            if c.github_repo else "")
                         + (f" ({c.github_detail})" if c.github_detail else ""))
            lines.append(f"- Fetched at (UTC): {c.fetched_at}")
            if lead.merged_rows:
                lines.append(f"- De-duplication: merged original rows {', '.join(str(n) for n in lead.merged_rows)}")
            lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def run(input_path: str, out_dir: str, fetcher: Fetcher, now: datetime,
        enricher=None) -> dict:
    import os
    os.makedirs(out_dir, exist_ok=True)
    leads = dedupe(load_leads(input_path))
    checked = []
    for lead in leads:
        try:
            checked.append(check_lead(lead, fetcher, now))
        except Exception as e:  # One page must not lose the results of all the others
            note = f"Check failed: {type(e).__name__}"
            checked.append(CheckedLead(
                lead=lead, fetched_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                site_class=SITE_BLOCKED, l1_note=note, l2_note=note, l3_note=note))
    if enricher is not None:  # M3 cross-check (optional, off by default, does not affect current grading rules)
        for c in checked:
            enricher(c, now)
    checked.sort(key=sort_key)
    rows = [row_of(c) for c in checked]
    write_csv(f"{out_dir}/cleaned.csv", rows)
    write_markdown(f"{out_dir}/report.md", checked, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    alive = [r for r in rows if r["grade"] != "D"]
    write_csv(f"{out_dir}/free_sample_10.csv", alive[:FREE_PACK_SIZE])
    write_csv(f"{out_dir}/paid_pack_40.csv",
              alive[FREE_PACK_SIZE:FREE_PACK_SIZE + PAID_PACK_SIZE])
    summary = {"total": len(rows),
               "grades": {g: sum(1 for r in rows if r["grade"] == g) for g in "ABCD"},
               "free_pack": min(len(alive), FREE_PACK_SIZE),
               "paid_pack": max(0, min(len(alive) - FREE_PACK_SIZE, PAID_PACK_SIZE))}
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Top 4 Lead cleaning and liveness verification (public HTTP, zero paid API)")
    ap.add_argument("input", help="raw list CSV  or  JSON")
    ap.add_argument("--out-dir", default="out", help="export directory (default out)")
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY_SEC, help="request interval (seconds)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC)
    ap.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    ap.add_argument("--now", default="", help="override current time (ISO, for testing)")
    ap.add_argument("--enrich", action="store_true",
                    help="Add DefiLlama+GitHub free public API cross-check columns (M3)")
    args = ap.parse_args(argv)
    now = parse_any_date(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print("--now format could not be parsed", file=sys.stderr)
        return 2
    fetcher = Fetcher(delay=args.delay, timeout=args.timeout, retries=args.retries)
    enricher = None
    if args.enrich:
        import enrich as _enrich
        enricher = _enrich.make_enricher()
    try:
        summary = run(args.input, args.out_dir, fetcher, now, enricher=enricher)
    except (OSError, ValueError, csv.Error) as e:
        print(f"error: {args.input}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
