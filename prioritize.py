"""Step 6 (brought forward): prioritize companies for job discovery.

Ranks companies by number of contacts (the reliable intro signal) and flags
"niche fit" — pharma / health / biotech / clinical / life-sciences / AI-ML —
detected from the company name AND the contacts' job titles. Pure local, no
external calls. Used to shrink ~hundreds of companies down to a focused,
budget-friendly set before any job lookups happen.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import config
from ingest import IngestResult


def _build_niche_regex() -> re.Pattern:
    # Longest-first so multi-word keywords ("machine learning") win over parts.
    kws = sorted(config.NICHE_KEYWORDS, key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(re.escape(k) for k in kws) + r")\b", re.IGNORECASE)


_NICHE_RE = _build_niche_regex()


def niche_keywords_in(text: str) -> list[str]:
    """Distinct niche keywords matched as WHOLE WORDS (so "ai" != "maintain")."""
    if not text:
        return []
    return sorted({m.group(0).lower() for m in _NICHE_RE.finditer(text)})


@dataclass
class CompanyPriority:
    normalized_name: str
    display_name: str
    contacts: int            # unique people
    intro_paths: int         # total mutual-friend links (>= contacts)
    niche_hits: list[str]    # which niche keywords matched

    @property
    def is_niche(self) -> bool:
        return bool(self.niche_hits)


def prioritize(result: IngestResult, tier: bool = False) -> list[CompanyPriority]:
    """Return companies ranked by contacts desc (then intro paths, then niche).

    If `tier` is True, keep only companies with a niche match.
    """
    items: list[CompanyPriority] = []
    for g in result.companies.values():
        positions = {c.position_display for c in g.contacts if c.positions}
        blob = g.display_name + " | " + " | ".join(sorted(positions))
        items.append(CompanyPriority(
            normalized_name=g.normalized_name,
            display_name=g.display_name,
            contacts=len(g.contacts),
            intro_paths=sum(len(c.mutual_friends) for c in g.contacts),
            niche_hits=niche_keywords_in(blob),
        ))

    if tier:
        items = [it for it in items if it.is_niche]

    items.sort(key=lambda it: (-it.contacts, -it.intro_paths, -len(it.niche_hits),
                               it.display_name.lower()))
    return items
