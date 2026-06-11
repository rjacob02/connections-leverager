"""Job discovery via the SimplifyJobs/New-Grad-Positions GitHub list (free).

A second, FREE job source alongside SerpApi (`jobs.py`). The community-maintained
repo ships a machine-readable `listings.json` of new-grad roles; we download it,
keep the active US postings, and normalize each into the same `JobPosting`
dataclass `jobs.py` uses. From there the existing pipeline takes over: candidates
land in the candidate cache, `--score` rates them against your résumé, and
`--report` shows them with intro paths.

Why this is clean: the repo already labels the true employer per posting, so —
unlike SerpApi — there's no cross-company noise to filter. No API key, no search
budget; the only later cost is the LLM scoring step.

Privacy: this is a public job board. We only DOWNLOAD a public file; nothing
about your connections is ever sent out. The match against your network is done
locally, after the download.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Callable, Optional

import config
from jobs import JobPosting

# Machine-readable listing feed (the README table is generated from this file).
LISTINGS_URL = config.NEWGRAD_LISTINGS_URL

# ---------------------------------------------------------------------------
# US-location filter
# ---------------------------------------------------------------------------
# This repo is US-centric; foreign roles are the exception. So we KEEP a posting
# unless every one of its locations is clearly non-US — that keeps state-coded
# ("Austin, TX"), keyword ("Remote in USA"), known-US-shorthand ("NYC", "SF"),
# and ambiguous bare-city/Remote entries, and drops only the clearly-foreign
# ones ("London, UK", "Toronto, ON, Canada").
_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}
# Common US city shorthands that carry no state code.
_US_CITIES = {"NYC", "SF", "LA", "DC"}
# Country / province markers that mean a location is NOT in the US.
_FOREIGN = {
    "UK", "CANADA", "INDIA", "GERMANY", "FRANCE", "IRELAND", "AUSTRALIA",
    "SINGAPORE", "JAPAN", "CHINA", "ISRAEL", "NETHERLANDS", "SPAIN",
    "SWITZERLAND", "SWEDEN", "POLAND", "BRAZIL", "MEXICO", "ROMANIA",
    "PORTUGAL", "ITALY", "DENMARK", "NORWAY", "FINLAND", "AUSTRIA", "BELGIUM",
    "CZECHIA", "HUNGARY", "PHILIPPINES", "MALAYSIA", "INDONESIA", "THAILAND",
    "VIETNAM", "KOREA", "TAIWAN", "HONGKONG", "UAE", "EGYPT", "NIGERIA",
    "KENYA", "ARGENTINA", "CHILE", "COLOMBIA", "PERU", "NZ", "SCOTLAND",
    "ENGLAND", "WALES",
    "ON", "BC", "QC", "AB",   # Canadian provinces
}


def _tokens(loc: str) -> list[str]:
    import re
    return [t.strip().upper().replace(".", "") for t in re.split(r"[\s,]+", loc) if t.strip()]


def _us_marker(loc: str) -> bool:
    import re
    ts = _tokens(loc)
    if any(t in _US_STATES for t in ts) or any(t in _US_CITIES for t in ts):
        return True
    return re.search(r"\b(remote in usa|united states|usa|u\.?s\.?a?)\b", loc, re.I) is not None


def _foreign_marker(loc: str) -> bool:
    return any(t in _FOREIGN for t in _tokens(loc))


def is_us_location(locations: Optional[list]) -> bool:
    """True unless every listed location is clearly non-US (see module note)."""
    if not locations:
        return True   # unknown location -> keep; the LLM/you can judge
    if any(_us_marker(l) for l in locations):
        return True
    return not any(_foreign_marker(l) for l in locations)


# ---------------------------------------------------------------------------
# Fetch + normalize
# ---------------------------------------------------------------------------
def fetch_listings(get_text: Optional[Callable[[str], str]] = None) -> list[dict]:
    """Download and parse listings.json. `get_text` is injectable for tests."""
    if get_text is None:
        def get_text(url: str) -> str:
            import requests
            resp = requests.get(url, timeout=config.HTTP_TIMEOUT_S)
            resp.raise_for_status()
            return resp.text
    data = json.loads(get_text(LISTINGS_URL))
    return data if isinstance(data, list) else []


def _posted_iso(epoch) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _to_posting(entry: dict) -> Optional[JobPosting]:
    title = (entry.get("title") or "").strip()
    company = (entry.get("company_name") or "").strip()
    url = (entry.get("url") or "").strip()
    if not title or not company or not url:
        return None
    locs = entry.get("locations") or []
    return JobPosting(
        company=company,
        employer=company,                       # repo labels the true employer
        title=title,
        url=url,                                 # real apply link -> idempotency key
        location="; ".join(locs),
        source="newgrad",
        description="",                          # feed has no description; title carries the signal
        posted_at=_posted_iso(entry.get("date_posted")),
        schedule_type=None,
        via=entry.get("source"),
    )


def active_us_postings(listings: list[dict], max_age_days: Optional[int] = None,
                       now_epoch: Optional[float] = None) -> list[JobPosting]:
    """Active, visible, US-locatable postings as deduped JobPostings (by url).

    The feed is a rolling ~12-month archive: roles keep `active: true` long after
    posting (the flag is rarely flipped off), so without a cutoff you'd score a
    year of likely-stale links. `max_age_days` (None = no cutoff) keeps only roles
    posted within that window — the curated README view is roughly the fresh set.
    Entries with no `date_posted` are kept (can't judge their age).
    """
    cutoff = None
    if max_age_days:
        import time
        now = now_epoch if now_epoch is not None else time.time()
        cutoff = now - max_age_days * 86400

    seen: set[str] = set()
    out: list[JobPosting] = []
    for e in listings:
        if not (e.get("active") and e.get("is_visible", True)):
            continue
        if not is_us_location(e.get("locations")):
            continue
        if cutoff is not None:
            dp = e.get("date_posted")
            if dp is not None and dp < cutoff:
                continue
        p = _to_posting(e)
        if p is None or p.url in seen:
            continue
        seen.add(p.url)
        out.append(p)
    return out
