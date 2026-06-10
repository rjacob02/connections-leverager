"""Free, no-scraping ATS slug auto-discovery.

The company-name -> ATS-slug mapping is the painful part of using the free
public ATS job-board APIs. This module guesses candidate slugs from a company
name and probes the PUBLIC job-board APIs (the same endpoints their own career
sites call) to see whether a board exists:

  - Greenhouse: https://boards-api.greenhouse.io/v1/boards/{slug}
                (returns the board's own "name" -> we fuzzy-verify the company)
  - Lever:      https://api.lever.co/v0/postings/{slug}?mode=json
  - Ashby:      https://api.ashbyhq.com/posting-api/job-board/{slug}

This is NOT scraping: these are documented JSON APIs intended for public
consumption, no auth, no quota. Discoveries are *proposed* for your review into
config/company_ats_map.json — nothing is trusted blindly (esp. Lever/Ashby,
which expose no company name to verify against).

`probe_company` takes an injectable `get_json` so the logic is unit-testable
without network access.
"""
from __future__ import annotations

import difflib
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

import config
from ingest import normalize_company

GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}"
LEVER_URL = "https://api.lever.co/v0/postings/{slug}?mode=json&limit=5"
ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"

_USER_AGENT = "ConnectionsLeverager/0.1 (personal job search; non-commercial)"


# ---------------------------------------------------------------------------
# Candidate slug generation
# ---------------------------------------------------------------------------
def candidate_slugs(display_name: str) -> list[tuple[str, bool]]:
    """Guess plausible ATS slugs from a company name, most-likely first.

    Returns (slug, is_full) tuples. `is_full` marks slugs derived from the WHOLE
    name (joined/hyphenated) vs. a generic first-token guess — the verifier
    trusts full-name slugs more, since first-token slugs ("charles", "icon")
    collide with unrelated companies.
    """
    base = normalize_company(display_name) or (display_name or "").lower()
    tokens = [t for t in base.split() if t not in {"and", "&"}]
    if not tokens:
        return []
    joined = "".join(tokens)          # "purduepharma"
    hyphen = "-".join(tokens)         # "purdue-pharma"
    first = tokens[0]                 # "purdue"
    out: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for cand, is_full in ((joined, True), (hyphen, True), (first, False)):
        cand = re.sub(r"[^a-z0-9-]", "", cand)
        if cand and cand not in seen:
            seen.add(cand)
            out.append((cand, is_full))
    return out


# ---------------------------------------------------------------------------
# Network layer (throttled GET with retry/backoff) — injectable for tests
# ---------------------------------------------------------------------------
_last_call = 0.0


def http_get_json(url: str) -> Optional[object]:
    """Throttled GET returning parsed JSON, or None on 404/error/non-JSON.

    Retries on 429 and 5xx with exponential backoff. Imports requests lazily so
    importing this module never requires the network stack.
    """
    global _last_call
    import requests

    for attempt in range(config.HTTP_MAX_RETRIES):
        wait = config.ATS_PROBE_INTERVAL_S - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            resp = requests.get(url, timeout=config.HTTP_TIMEOUT_S,
                                headers={"User-Agent": _USER_AGENT})
        except requests.RequestException:
            return None
        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError:
                return None
        if resp.status_code == 404:
            return None
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            time.sleep(config.HTTP_BACKOFF_BASE_S ** attempt)
            continue
        return None
    return None


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------
@dataclass
class DiscoveryHit:
    company: str
    ats: str                 # greenhouse | lever | ashby
    slug: str
    confidence: float        # 0-1
    verified: bool           # True only when a company name confirmed the match
    evidence: str            # board name or job count, for your review


def _name_match(a: str, b: str) -> float:
    return difflib.SequenceMatcher(
        None, normalize_company(a) or a.lower(), normalize_company(b) or b.lower()
    ).ratio()


def _probe_greenhouse(slug, company, get_json, is_full) -> Optional[DiscoveryHit]:
    data = get_json(GREENHOUSE_URL.format(slug=slug))
    if not isinstance(data, dict) or "name" not in data:
        return None
    board_name = str(data.get("name") or "")
    conf = _name_match(company, board_name)
    # First-token slugs need a STRONG match (else "charles" matches Charles
    # Schwab). Full-name slugs are accepted at the lower MIN threshold.
    if is_full:
        if conf < config.ATS_NAME_MATCH_MIN:
            return None
        verified = conf >= config.ATS_NAME_MATCH_STRONG or conf >= 0.7
    else:
        if conf < config.ATS_NAME_MATCH_STRONG:
            return None
        verified = True
    return DiscoveryHit(company, "greenhouse", slug, round(conf, 2), verified,
                        f'board "{board_name}"')


def _probe_lever(slug, company, get_json, is_full) -> Optional[DiscoveryHit]:
    # Lever exposes no company name to verify, so only trust full-name slugs.
    if not is_full:
        return None
    data = get_json(LEVER_URL.format(slug=slug))
    if not isinstance(data, list) or not data:
        return None
    hosted = str((data[0] or {}).get("hostedUrl", ""))
    strong = f"jobs.lever.co/{slug}" in hosted
    return DiscoveryHit(company, "lever", slug, 0.6 if strong else 0.5, False,
                        f"{len(data)} postings (name unverified)")


def _probe_ashby(slug, company, get_json, is_full) -> Optional[DiscoveryHit]:
    if not is_full:
        return None
    data = get_json(ASHBY_URL.format(slug=slug))
    if not isinstance(data, dict):
        return None
    jobs = data.get("jobs")
    if not jobs:
        return None
    return DiscoveryHit(company, "ashby", slug, 0.5, False,
                        f"{len(jobs)} postings (name unverified)")


def probe_company(company: str,
                  get_json: Callable[[str], object] = http_get_json,
                  ) -> Optional[DiscoveryHit]:
    """Probe Greenhouse/Lever/Ashby for `company`; return the best hit or None.

    Greenhouse is tried first per candidate because it can verify by company
    name. A verified Greenhouse hit short-circuits immediately.
    """
    best: Optional[DiscoveryHit] = None
    for slug, is_full in candidate_slugs(company):
        for prober in (_probe_greenhouse, _probe_lever, _probe_ashby):
            hit = prober(slug, company, get_json, is_full)
            if hit is None:
                continue
            if hit.verified:
                return hit
            if best is None or hit.confidence > best.confidence:
                best = hit
    return best
