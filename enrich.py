#!/usr/bin/env python3
"""M3 cross-checks against additional data sources (weekly data factory v2).

On top of clean_leads.py's current L1/L2/L3 grading, two free public data
sources are cross-checked. Results are written as traces into new columns of
the cleaned output only and never change the current grading rules:

  1. DefiLlama free public API (no key): look up the protocol registry by
     project slug
     GET https://api.llama.fi/protocol/{slug}
     A hit is recorded as verified, with the protocol name/category/chain
     count; 404/errors are recorded as unverified, with a trace.
     Note: the /raises endpoint moved behind a paywall (HTTP 402, measured
     2026-12-26), so it is not used.
  2. GitHub public API (unauthenticated free quota): for github.com/{owner}/
     {repo} repositories appearing in list fields or homepage links, count
     commits in the last 7 days
     GET https://api.github.com/repos/{owner}/{repo}/commits?since=...&per_page=100
     Rate limits (403) / 404 / errors are recorded as unverified with a
     trace; numbers come only from API responses.

Hard boundaries: zero paid keys, pure standard library, only the two official
public endpoints above; anything unreachable is recorded as unverified -
never fabricated.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

VERIFIED = "Verified"
UNVERIFIED = "Unverified"

USER_AGENT = "Top4LeadChecker/0.1 (public-web-check; no-login; contact: none)"
DEFILLAMA_PROTOCOL_URL = "https://api.llama.fi/protocol/{slug}"
GITHUB_COMMITS_URL = ("https://api.github.com/repos/{repo}/commits"
                      "?since={since}&per_page=100")
GITHUB_WINDOW_DAYS = 7

# Reserved github.com paths (not repository owners)
GITHUB_RESERVED_OWNERS = frozenset({
    "features", "about", "pricing", "login", "join", "explore", "topics",
    "trending", "collections", "marketplace", "sponsors", "settings",
    "notifications", "search", "orgs", "users", "new", "blog", "events",
    "contact", "security", "enterprise", "team", "readme", "site",
})

DEFILLAMA_LINK_RE = re.compile(r"defillama\.com/(?:protocol|raises)/([a-z0-9][a-z0-9\-]*)")
GITHUB_REPO_RE = re.compile(r"github\.com/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)")


# ---------------- JSON fetching (injectable; tests substitute a mock) ----------------

def fetch_json(url: str, timeout: float = 15.0):
    """Return (status, data, error): status is the HTTP status code (None when
    no response), data is the parsed JSON (None on failure), error is a
    trace string."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(8 * 1024 * 1024)
            try:
                return resp.status, json.loads(raw.decode("utf-8", errors="replace")), ""
            except ValueError:
                return resp.status, None, "invalid_json"
    except urllib.error.HTTPError as e:
        body = None
        try:
            raw = e.read(1024 * 1024)
            body = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            body = None
        return e.code, body, f"http_{e.code}"
    except Exception as e:  # Timeout/DNS/transport errors: trace, do not crash
        return None, None, f"error:{type(e).__name__}"


# ---------------- DefiLlama ----------------

def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s


def defillama_slug_candidates(lead) -> list[str]:
    """Slug candidates: defillama.com/protocol|raises/{slug} links found in list
    fields first, then a slugified project name. De-duplicated, order kept."""
    out: list[str] = []
    seen: set[str] = set()
    for field_value in (lead.funding_url, lead.website, lead.x_url, lead.tg_url):
        for m in DEFILLAMA_LINK_RE.findall(field_value or ""):
            if m not in seen:
                seen.add(m)
                out.append(m)
    s = slugify(lead.name)
    # Names that cannot be slugified (e.g. containing Chinese) produce no candidate, avoiding meaningless requests
    if s and re.search(r"[a-z]", s) and s not in seen:
        out.append(s)
    return out


def parse_protocol(data) -> dict:
    """Extract trace fields from a /protocol/{slug} response; return an empty
    dict when the structure does not match."""
    if not isinstance(data, dict) or not data.get("name"):
        return {}
    chains = data.get("chains") or []
    return {"name": str(data.get("name", "")),
            "category": str(data.get("category", "") or ""),
            "symbol": str(data.get("symbol", "") or ""),
            "chains": len(chains) if isinstance(chains, list) else 0}


class DefiLlamaChecker:
    def __init__(self, fetch=fetch_json):
        self.fetch = fetch

    def check(self, lead) -> tuple[str, str]:
        """Return (defillama_status, defillama_detail)."""
        candidates = defillama_slug_candidates(lead)
        if not candidates:
            return UNVERIFIED, "No usable slug candidates (the name cannot be slug -ified and the list has no defillama link)"
        traces: list[str] = []
        for slug in candidates:
            url = DEFILLAMA_PROTOCOL_URL.format(slug=slug)
            try:
                status, data, error = self.fetch(url)
            except Exception as e:  # Exceptions from the injected fetch are traced the same way
                traces.append(f"slug={slug} -> error:{type(e).__name__}")
                continue
            if status == 200:
                info = parse_protocol(data)
                if info:
                    detail = (f"slug={slug} -> 200 protocol registry hit: {info['name']}"
                              f" / Category {info['category'] or '-'}"
                              f" / symbol {info['symbol'] or '-'}"
                              f" / chains {info['chains']}")
                    return VERIFIED, detail
                traces.append(f"slug={slug} -> 200 but the returned structure has no name field")
            else:
                traces.append(f"slug={slug} -> {status if status is not None else error}")
        return UNVERIFIED, "\N{FULLWIDTH SEMICOLON}".join(traces)


# ---------------- GitHub ----------------

def extract_github_repo(urls) -> str:
    """Extract the first github.com/{owner}/{repo} from a set of URLs (skipping reserved paths)."""
    for u in urls or []:
        for owner, repo in GITHUB_REPO_RE.findall(u or ""):
            if owner.lower() in GITHUB_RESERVED_OWNERS:
                continue
            repo = repo[:-4] if repo.lower().endswith(".git") else repo
            if repo.lower() in ("", "about", "features"):
                continue
            return f"{owner}/{repo}"
    return ""


def parse_commits_count(data) -> int | None:
    if isinstance(data, list):
        return len(data)
    return None


class GitHubChecker:
    def __init__(self, fetch=fetch_json):
        self.fetch = fetch

    def check(self, repo: str, now: datetime) -> tuple[str, str, str]:
        """Return (github_status, github_commits_7d, trace).
        The commit count is written only when the full list was retrieved;
        a full page (100) is written as ">=100"."""
        if not repo:
            return UNVERIFIED, "", "Neither the list nor the website homepage yielded a GitHub repository link"
        since = (now - timedelta(days=GITHUB_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = GITHUB_COMMITS_URL.format(
            repo=repo, since=urllib.parse.quote(since, safe=""))
        try:
            status, data, error = self.fetch(url)
        except Exception as e:
            return UNVERIFIED, "", f"{repo} -> error:{type(e).__name__}"
        if status == 200:
            n = parse_commits_count(data)
            if n is None:
                return UNVERIFIED, "", f"{repo} -> 200 but returned a non-list structure"
            return VERIFIED, (">=100" if n >= 100 else str(n)), \
                f"{repo} -> 200, in the last {GITHUB_WINDOW_DAYS} days commits list {n}  items (since={since})"
        if status == 403 and isinstance(data, dict) \
                and "rate limit" in str(data.get("message", "")).lower():
            return UNVERIFIED, "", f"{repo} -> 403 unauthenticated quota rate limit (rate limit), unverified"
        if status == 404:
            return UNVERIFIED, "", f"{repo} -> 404 repository not found, unverified"
        return UNVERIFIED, "", f"{repo} -> {status if status is not None else error}, unverified"


# ---------------- The enricher injected into clean_leads ----------------

def make_enricher(dl_checker: DefiLlamaChecker | None = None,
                  gh_checker: GitHubChecker | None = None):
    """Return enricher(checked, now) for clean_leads.run(..., enricher=...).
    It only fills the new columns and never touches L1/L2/L3 or the overall
    grade; any exception is recorded as an unverified trace and never
    interrupts the main flow."""
    dl = dl_checker or DefiLlamaChecker()
    gh = gh_checker or GitHubChecker()

    def enricher(checked, now: datetime):
        lead = checked.lead
        try:
            checked.defillama_status, checked.defillama_detail = dl.check(lead)
        except Exception as e:
            checked.defillama_status = UNVERIFIED
            checked.defillama_detail = f"verification error error:{type(e).__name__}"
        urls: list[str] = [lead.website, lead.x_url, lead.tg_url, lead.funding_url]
        urls += [c.get("value", "") for c in checked.contacts]
        urls += list(getattr(checked, "page_links", []) or [])
        repo = extract_github_repo(urls)
        checked.github_repo = repo
        try:
            status, commits, trace = gh.check(repo, now)
            checked.github_status = status
            checked.github_commits_7d = commits
            checked.github_detail = trace
        except Exception as e:
            checked.github_status = UNVERIFIED
            checked.github_commits_7d = ""
            checked.github_detail = f"verification error error:{type(e).__name__}"

    return enricher
