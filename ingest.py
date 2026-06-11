"""Step 1-2: ingest LinkedIn `Connections.csv` exports and group by company.

Pure local CSV parsing + normalization. No external calls, no LLM, no network.

LinkedIn's native export prepends a variable-length "Notes:" preamble before
the real header, so we detect the header row (the line starting with
"First Name") instead of hardcoding `skiprows`.
"""
from __future__ import annotations

import difflib
import io
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

import config


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass
class Contact:
    """One unique person, possibly reachable via several mutual friends."""
    name: str                                                # first-seen spelling
    positions: list[str] = field(default_factory=list)       # distinct, first-seen order
    mutual_friends: list[str] = field(default_factory=list)  # distinct, sorted

    @property
    def position_display(self) -> str:
        return " / ".join(self.positions)

    @property
    def via_display(self) -> str:
        """'Alice' | 'Alice and Bob' | 'Alice, Bob and Carol'."""
        f = self.mutual_friends
        if not f:
            return ""
        if len(f) == 1:
            return f[0]
        return ", ".join(f[:-1]) + " and " + f[-1]


@dataclass
class CompanyGroup:
    normalized_name: str        # matching key (lowercased, suffix-stripped)
    display_name: str           # cleanest spelling seen (or alias canonical)
    display_locked: bool = False  # True once an alias canonical sets the label
    _people: dict[str, Contact] = field(default_factory=dict)   # person key -> Contact

    @property
    def contacts(self) -> list[Contact]:
        return list(self._people.values())

    def add_contact(self, name: str, position: str, friend: str) -> None:
        """Merge one CSV row in, deduping the same person across friends.

        The same person reached via two friends becomes ONE contact carrying
        both intro paths — not two contacts (which would inflate the count).
        """
        key = _normalize_person_name(name)
        person = self._people.get(key)
        if person is None:
            person = Contact(name=name)
            self._people[key] = person
        if position and position not in person.positions:
            person.positions.append(position)
        if friend and friend not in person.mutual_friends:
            person.mutual_friends.append(friend)
            person.mutual_friends.sort(key=str.lower)


@dataclass
class IngestResult:
    companies: dict[str, CompanyGroup]      # normalized_name -> group
    friends: list[str]                      # friend names, in file order
    files_ok: list[str]
    files_skipped: list[tuple[str, str]]    # (filename, reason)
    rows_read: int
    rows_dropped_no_company: int
    targets: set = field(default_factory=set)   # normalized keys of user target companies

    @property
    def total_contacts(self) -> int:
        return sum(len(g.contacts) for g in self.companies.values())


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[.,]")
_WS_RE = re.compile(r"\s+")
# A trailing parenthetical qualifier: "Acme (formerly Foo)" -> "Acme".
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")
# A space-delimited separator that introduces a branch/region qualifier:
# "X - North American Branch" -> "X".  Intra-word hyphens (Mercedes-Benz) are
# untouched because we require whitespace on both sides.
_QUALIFIER_SEP_RE = re.compile(r"\s+[-–—|]\s+")


def normalize_company(raw: str | None) -> str | None:
    """Return a normalized matching key for a company name, or None if empty.

    Deterministic, free, offline. Steps:
      1. trim / collapse whitespace
      2. drop a trailing parenthetical qualifier  "Acme (EMEA)" -> "Acme"
      3. drop a branch/region qualifier after a " - " / " | " separator
         "X - North American Branch" -> "X"
      4. lowercase and strip trailing legal suffixes (Inc., LLC, Ltd, ...)
    so "Veeva Systems, Inc." and "Veeva Systems" match. Never returns an empty
    string for non-empty input. Ambiguous cases (Purdue vs Purdue Pharma) are
    NOT guessed here — use the alias map (see resolve_company).
    """
    if raw is None:
        return None
    s = _WS_RE.sub(" ", raw.strip())
    if not s:
        return None
    # 2. trailing parenthetical (only if something remains)
    stripped = _TRAILING_PAREN_RE.sub("", s).strip()
    if stripped:
        s = stripped
    # 3. branch/region qualifier after a space-delimited separator (only if a
    #    real prefix remains, so "- Foo" isn't reduced to nothing)
    head = _QUALIFIER_SEP_RE.split(s, maxsplit=1)[0].strip()
    if head:
        s = head
    # 4. lowercase + token-level suffix strip
    key = s.lower()
    tokens = [t for t in (_PUNCT_RE.sub("", tok) for tok in key.split(" ")) if t]
    while len(tokens) > 1 and tokens[-1] in config.COMPANY_SUFFIXES:
        tokens.pop()
    normalized = " ".join(tokens)
    return normalized or key       # fall back if the name was *only* a suffix


def _normalize_person_name(name: str) -> str:
    """Key for deduping the same person across friends (case/space-insensitive)."""
    return _WS_RE.sub(" ", (name or "").strip()).lower()


def friend_name_from_path(path: Path) -> str:
    """The friend's name is the filename without its extension."""
    return path.stem.strip()


# ---------------------------------------------------------------------------
# Alias map (manual, authoritative) — for variants normalization can't resolve
# ---------------------------------------------------------------------------
def load_aliases(path: Path) -> dict[str, str]:
    """Load `company_aliases.json` (variant -> canonical display name).

    Returns a lookup keyed by the *normalized* variant, so matching is robust to
    case/suffix/qualifier differences. The canonical name also maps to itself so
    its own spelling stays stable. Missing/blank/invalid file -> empty dict.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}

    lookup: dict[str, str] = {}
    for variant, canonical in raw.items():
        if not isinstance(canonical, str) or not canonical.strip():
            continue
        canonical = canonical.strip()
        vkey = normalize_company(variant)
        ckey = normalize_company(canonical)
        if vkey:
            lookup[vkey] = canonical
        if ckey:
            lookup[ckey] = canonical      # canonical spelling resolves to itself
    return lookup


def load_target_companies(path: Path) -> list[str]:
    """Load `target_companies.json` — a JSON list of company names to also search
    (places you want to target regardless of whether a friend connects you)."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "[]")
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip() for x in data if str(x).strip()]


def add_target_companies(result: "IngestResult", names, aliases: dict | None = None) -> "IngestResult":
    """Inject user target companies into an ingest result.

    Each becomes a CompanyGroup (empty if no friend is there) and its key is
    recorded in result.targets so discovery always includes it, even under the
    niche tier. Targets that already appear via a friend keep their contacts.
    """
    for name in names or []:
        if not str(name).strip():
            continue
        resolved = resolve_company(str(name), aliases)
        if resolved is None:
            continue
        key, display, from_alias = resolved
        result.targets.add(key)
        if key not in result.companies:
            result.companies[key] = CompanyGroup(
                normalized_name=key, display_name=display, display_locked=bool(from_alias))
    return result


def resolve_company(raw: str, aliases: dict[str, str] | None = None):
    """Resolve a raw company name to (normalized_key, display_name, from_alias).

    Applies deterministic normalization, then the manual alias map (if any).
    Returns None if the name is empty. When an alias matches, the canonical name
    drives BOTH the grouping key and the display name (from_alias=True), so every
    variant collapses into one group with one clean, user-chosen label.
    """
    base = normalize_company(raw)
    if base is None:
        return None
    if aliases:
        canonical = aliases.get(base)
        if canonical:
            return normalize_company(canonical) or base, canonical, True
    return base, raw.strip(), False


# ---------------------------------------------------------------------------
# File loading
# ---------------------------------------------------------------------------
def _locate_header(lines: list[str]) -> int | None:
    """0-based index of the row starting with 'First Name', or None."""
    for i, line in enumerate(lines):
        if line.lstrip().lower().startswith("first name"):
            return i
    return None


def load_connections_file(path: Path):
    """Parse one friend's Connections.csv.

    Returns (records, rows_read, rows_dropped_no_company) where records is a
    list of (raw_company, name, position, friend). Returns None if the file has
    no detectable header or no Company column.
    """
    friend = friend_name_from_path(path)
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None

    lines = raw.splitlines(keepends=True)
    header_idx = _locate_header(lines)
    if header_idx is None:
        return None

    # Slice from the real header onward, discarding the preamble entirely, then
    # let pandas parse a clean CSV (robust even if the preamble has odd commas).
    csv_text = "".join(lines[header_idx:])
    try:
        df = pd.read_csv(io.StringIO(csv_text), dtype=str, keep_default_na=False)
    except Exception:
        return None

    # Case-insensitive column lookup; handle missing columns gracefully.
    df.columns = [str(c).strip() for c in df.columns]
    col = {c.lower(): c for c in df.columns}
    company_col = col.get("company")
    if company_col is None:
        return None
    first_col, last_col, pos_col = col.get("first name"), col.get("last name"), col.get("position")

    records: list[tuple[str, str, str, str]] = []
    rows_read = len(df)
    rows_dropped = 0
    for _, row in df.iterrows():
        company_raw = str(row.get(company_col, "")).strip()
        if not company_raw:                 # drop rows with no company
            rows_dropped += 1
            continue
        first = str(row.get(first_col, "")).strip() if first_col else ""
        last = str(row.get(last_col, "")).strip() if last_col else ""
        position = str(row.get(pos_col, "")).strip() if pos_col else ""
        name = f"{first} {last}".strip()
        records.append((company_raw, name, position, friend))

    return records, rows_read, rows_dropped


# ---------------------------------------------------------------------------
# Folder ingestion + grouping
# ---------------------------------------------------------------------------
def ingest_folder(csv_dir: Path, aliases: dict[str, str] | None = None) -> IngestResult:
    """Ingest every *.csv in a folder and group contacts by normalized company.

    One-to-many: a company maps to a list of unique contacts (the same person
    reached via two friends is merged into one contact carrying both intro
    paths). `aliases` is an optional normalized-variant -> canonical lookup from
    load_aliases().
    """
    csv_dir = Path(csv_dir)
    companies: dict[str, CompanyGroup] = {}
    friends: list[str] = []
    files_ok: list[str] = []
    files_skipped: list[tuple[str, str]] = []
    rows_read = 0
    rows_dropped = 0

    files = sorted(
        (p for p in csv_dir.iterdir() if p.is_file() and p.suffix.lower() == ".csv"),
        key=lambda p: p.name.lower(),
    )

    for path in files:
        loaded = load_connections_file(path)
        if loaded is None:
            files_skipped.append((path.name, "no 'First Name' header row or no Company column"))
            continue
        records, r_read, r_drop = loaded
        rows_read += r_read
        rows_dropped += r_drop
        friends.append(friend_name_from_path(path))
        files_ok.append(path.name)

        for company_raw, name, position, friend in records:
            resolved = resolve_company(company_raw, aliases)
            if resolved is None:
                rows_dropped += 1
                continue
            key, display, from_alias = resolved
            group = companies.get(key)
            if group is None:
                group = CompanyGroup(normalized_name=key, display_name=display,
                                     display_locked=from_alias)
                companies[key] = group
            elif not group.display_locked:
                # Prefer an alias canonical (and lock it); otherwise keep the
                # shortest/cleanest original spelling across merged variants.
                if from_alias:
                    group.display_name, group.display_locked = display, True
                elif len(display) < len(group.display_name):
                    group.display_name = display
            group.add_contact(name=name, position=position, friend=friend)

    return IngestResult(
        companies=companies,
        friends=friends,
        files_ok=files_ok,
        files_skipped=files_skipped,
        rows_read=rows_read,
        rows_dropped_no_company=rows_dropped,
    )


# ---------------------------------------------------------------------------
# Possible-duplicate detector (suggestion only — never auto-merges)
# ---------------------------------------------------------------------------
@dataclass
class DuplicateSuggestion:
    display_a: str
    display_b: str
    contacts_a: int
    contacts_b: int
    reason: str           # "one name contains the other" or "NN% similar"


def find_possible_duplicates(result: IngestResult,
                             threshold: float | None = None,
                             max_suggestions: int = 40) -> list[DuplicateSuggestion]:
    """Suggest company groups that look like the same employer.

    Catches two cases deterministic normalization misses:
      - one name is a token-prefix of another  ("purdue" vs "purdue pharma")
      - fuzzy string similarity >= threshold    (typos / minor reorderings)

    To stay cheap on large lists, only compares names sharing the same first 3
    characters (prefix variants and most typos do). Pure suggestion — you decide
    what to add to company_aliases.json.
    """
    if threshold is None:
        threshold = config.DUP_SIMILARITY_THRESHOLD

    groups = list(result.companies.values())
    buckets: dict[str, list] = defaultdict(list)
    for g in groups:
        buckets[g.normalized_name[:3]].append(g)

    suggestions: list[DuplicateSuggestion] = []
    seen: set[tuple[str, str]] = set()
    for bucket in buckets.values():
        for i in range(len(bucket)):
            for j in range(i + 1, len(bucket)):
                a, b = bucket[i], bucket[j]
                ta, tb = a.normalized_name.split(), b.normalized_name.split()
                shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
                is_prefix = longer[: len(shorter)] == shorter
                ratio = difflib.SequenceMatcher(None, a.normalized_name, b.normalized_name).ratio()
                if not (is_prefix or ratio >= threshold):
                    continue
                pair = tuple(sorted((a.display_name, b.display_name)))
                if pair in seen:
                    continue
                seen.add(pair)
                suggestions.append(DuplicateSuggestion(
                    display_a=a.display_name,
                    display_b=b.display_name,
                    contacts_a=len(a.contacts),
                    contacts_b=len(b.contacts),
                    reason="one name contains the other" if is_prefix else f"{ratio:.0%} similar",
                ))
    # Most impactful first (by combined contact count).
    suggestions.sort(key=lambda s: -(s.contacts_a + s.contacts_b))
    return suggestions[:max_suggestions]
