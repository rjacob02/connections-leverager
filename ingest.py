"""Step 1-2: ingest LinkedIn `Connections.csv` exports and group by company.

Pure local CSV parsing + normalization. No external calls, no LLM, no network.

LinkedIn's native export prepends a variable-length "Notes:" preamble before
the real header, so we detect the header row (the line starting with
"First Name") instead of hardcoding `skiprows`.
"""
from __future__ import annotations

import io
import re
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
    display_name: str           # first-seen original spelling, for display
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

    @property
    def total_contacts(self) -> int:
        return sum(len(g.contacts) for g in self.companies.values())


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[.,]")
_WS_RE = re.compile(r"\s+")


def normalize_company(raw: str | None) -> str | None:
    """Return a normalized matching key for a company name, or None if empty.

    Trims/collapses whitespace, lowercases, and strips trailing legal suffixes
    (Inc., LLC, Ltd, ...) so "Veeva Systems, Inc." and "Veeva Systems" match.
    Never returns an empty string for non-empty input.
    """
    if raw is None:
        return None
    s = _WS_RE.sub(" ", raw.strip())
    if not s:
        return None
    key = s.lower()
    # strip commas/periods from each token, drop tokens that were pure punctuation
    tokens = [t for t in (_PUNCT_RE.sub("", tok) for tok in key.split(" ")) if t]
    # strip one or more trailing legal suffixes ("Foo Co Ltd" -> "foo")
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
def ingest_folder(csv_dir: Path) -> IngestResult:
    """Ingest every *.csv in a folder and group contacts by normalized company.

    One-to-many: a company maps to a list of contacts. The same person reached
    via two friends is kept twice on purpose — two intro paths is a stronger
    signal than one.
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
            key = normalize_company(company_raw)
            if key is None:
                rows_dropped += 1
                continue
            group = companies.get(key)
            if group is None:
                group = CompanyGroup(normalized_name=key, display_name=company_raw.strip())
                companies[key] = group
            group.add_contact(name=name, position=position, friend=friend)

    return IngestResult(
        companies=companies,
        friends=friends,
        files_ok=files_ok,
        files_skipped=files_skipped,
        rows_read=rows_read,
        rows_dropped_no_company=rows_dropped,
    )
