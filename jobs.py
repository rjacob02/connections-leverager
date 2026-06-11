"""Step 4 / 6b: job discovery via SerpApi Google Jobs (the primary source).

Why SerpApi: the company list skews enterprise/pharma, which mostly isn't on
the free Greenhouse/Lever/Ashby APIs (auto-discovery confirmed ~1 hit in 50).
SerpApi's Google Jobs engine takes a company NAME (no slug) and covers any
employer. Paid Starter plan: 1,000 searches/month, 200/hour.

This module is a pluggable source: `search_company()` returns normalized
JobPosting objects. It does NOT score (that's scorer.py) or store (db.py). The
network layer is injectable so the parsing/filtering logic is testable offline.

Privacy: only the company name + role keywords + location are sent to SerpApi.
No connection names, positions, or friend data ever leave the machine.
"""
from __future__ import annotations

import difflib
import hashlib
import re
import time
from dataclasses import asdict, dataclass
from typing import Callable, Optional

import config
from ingest import resolve_company

SERPAPI_URL = "https://serpapi.com/search.json"


class SerpApiError(Exception):
    """Raised when SerpApi returns an error (bad key, quota exhausted, etc.)."""


@dataclass
class JobPosting:
    company: str             # the company we searched for (display name)
    employer: str            # the posting's actual employer (company_name)
    title: str
    url: str                 # stable unique key for idempotency
    location: str
    source: str              # "serpapi"
    description: str
    posted_at: Optional[str]
    schedule_type: Optional[str]
    via: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Network layer (throttled GET with retry/backoff) — injectable for tests
# ---------------------------------------------------------------------------
_last_call = 0.0


def http_get_json(url: str, params: dict) -> Optional[dict]:
    """Throttled SerpApi GET. Retries 429/5xx with backoff. requests is lazy."""
    global _last_call
    import requests

    last_err = None
    for attempt in range(config.HTTP_MAX_RETRIES):
        wait = config.SERPAPI_MIN_INTERVAL_S - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            resp = requests.get(url, params=params, timeout=config.HTTP_TIMEOUT_S)
        except requests.RequestException as e:
            # Transient network blip (timeout/connection reset) — retry with backoff
            # rather than aborting the whole run.
            last_err = e
            time.sleep(config.HTTP_BACKOFF_BASE_S ** attempt)
            continue
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            last_err = f"HTTP {resp.status_code}"
            time.sleep(config.HTTP_BACKOFF_BASE_S ** attempt)
            continue
        try:
            return resp.json()
        except ValueError:
            raise SerpApiError(f"non-JSON response (HTTP {resp.status_code})")
    raise SerpApiError(f"exhausted retries ({last_err})")


def _serpapi_search(q: str, location: str, api_key: str,
                    get_json: Callable[[str, dict], object]) -> list[dict]:
    """Run one Google Jobs search (= 1 SerpApi unit). Returns jobs_results."""
    params = {
        "engine": "google_jobs",
        "q": q,
        "location": location,
        "hl": config.SERPAPI_HL,
        "gl": config.SERPAPI_GL,
        "api_key": api_key,
    }
    data = get_json(SERPAPI_URL, params)
    if not isinstance(data, dict):
        return []
    if data.get("error"):
        # SerpApi reports "Google Jobs hasn't returned any results..." as an
        # error too — treat that one as simply "no jobs", raise on the rest.
        msg = str(data["error"])
        if "hasn't returned any results" in msg or "haven't returned any results" in msg:
            return []
        raise SerpApiError(msg)
    results = data.get("jobs_results")
    return results if isinstance(results, list) else []


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def _job_url(company: str, job: dict) -> str:
    """A stable unique URL/key for idempotency.

    Prefer a real apply link, then SerpApi's share_link, then a deterministic
    synthetic key derived from company+title+location (so the same posting maps
    to the same key across runs and is only scored once).
    """
    opts = job.get("apply_options") or []
    if isinstance(opts, list) and opts:
        link = (opts[0] or {}).get("link")
        if link:
            return str(link)
    if job.get("share_link"):
        return str(job["share_link"])
    seed = f"{company}|{job.get('title','')}|{job.get('location','')}".lower()
    return "gjob:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()


def _to_posting(company: str, job: dict) -> JobPosting:
    ext = job.get("detected_extensions") or {}
    return JobPosting(
        company=company,
        employer=(job.get("company_name") or "").strip(),
        title=(job.get("title") or "").strip(),
        url=_job_url(company, job),
        location=(job.get("location") or "").strip(),
        source="serpapi",
        description=job.get("description") or "",
        posted_at=ext.get("posted_at"),
        schedule_type=ext.get("schedule_type"),
        via=job.get("via"),
    )


# ---------------------------------------------------------------------------
# Cheap entry-level pre-filter (before the LLM, to save calls)
# ---------------------------------------------------------------------------
def _has_phrase(text: str, phrase: str) -> bool:
    return re.search(r"\b" + re.escape(phrase) + r"\b", text) is not None


def _max_years_required(text: str) -> Optional[int]:
    yrs = [int(m) for m in re.findall(r"(\d{1,2})\s*\+?\s*years?", text)]
    return max(yrs) if yrs else None


def same_employer(expected_norm: str, employer: str,
                  aliases: Optional[dict] = None) -> bool:
    """Does a posting's employer match the company we searched for?

    Google Jobs returns any posting matching the query terms, including roles at
    OTHER companies (e.g. staffing firms) that merely mention the company. Since
    the whole point is a referral from someone AT that company, we keep a posting
    only when its employer resolves to the same normalized company (alias-aware),
    allowing subsidiaries via token containment. Empty employer -> keep (rare).
    """
    if not employer:
        return True
    resolved = resolve_company(employer, aliases or {})
    if resolved is None:
        return True
    emp = resolved[0]
    if emp == expected_norm:
        return True
    a, b = set(expected_norm.split()), set(emp.split())
    if a and b and (a <= b or b <= a):       # subsidiary / variant
        return True
    # Prefix match for trading-name suffixes ("Moderna" vs "ModernaTX"), with a
    # length guard so short names don't over-match ("SAP" vs "Sapient").
    if min(len(expected_norm), len(emp)) >= 5 and (
            emp.startswith(expected_norm) or expected_norm.startswith(emp)):
        return True
    return difflib.SequenceMatcher(None, expected_norm, emp).ratio() >= 0.9


def is_plausibly_entry_level(title: str, description: str = "") -> bool:
    """Drop obviously-senior roles before the LLM; keep entry & ambiguous ones.

    Deliberately permissive: titles vary ("Associate", "Engineer I", etc.), so
    we only reject clear seniority signals and let the LLM judge the rest.
    """
    t = (title or "").lower()
    if any(_has_phrase(t, w) for w in config.SENIOR_EXCLUDE):
        return False
    if any(_has_phrase(t, w) for w in config.ENTRY_LEVEL_INCLUDE):
        return True
    yrs = _max_years_required(t + " " + (description or "").lower())
    if yrs is not None and yrs >= config.SENIOR_YEARS_MIN:
        return False
    return True   # ambiguous -> let the LLM decide on content


# ---------------------------------------------------------------------------
# Per-company search across role families
# ---------------------------------------------------------------------------
def search_company(company: str, api_key: str,
                   get_json: Callable[[str, dict], object] = http_get_json,
                   role_families: Optional[list[dict]] = None,
                   location: Optional[str] = None) -> list[JobPosting]:
    """Search Google Jobs for `company` across each role family.

    Returns deduped JobPostings (by url). Does ONE search per role family, so
    the caller should budget len(role_families) searches per company.
    """
    role_families = role_families if role_families is not None else config.ROLE_FAMILIES
    location = location if location is not None else config.JOB_LOCATION

    seen: set[str] = set()
    postings: list[JobPosting] = []
    for fam in role_families:
        q = f'{company} {fam["terms"]}'
        for job in _serpapi_search(q, location, api_key, get_json):
            p = _to_posting(company, job)
            if not p.title or p.url in seen:
                continue
            seen.add(p.url)
            postings.append(p)
    return postings
