"""Step 3: SQLite storage — idempotent and re-normalization-safe.

Design (see project README "On normalization"):
  - `companies` and `connections` are DERIVED from the CSVs + alias map and are
    regenerated on every run. Improving normalization later just means re-running.
  - `jobs` hold the expensive LLM fit-scores and are keyed by `job_url`, which is
    INDEPENDENT of company normalization. So merging two company names later
    never invalidates a paid-for score — at most a job's company_id is re-pointed
    to the canonical company. We NEVER delete a company that still has jobs, and
    we NEVER re-score an existing job_url.

One sqlite connection per run (passed around), parameterized queries throughout.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import config
from ingest import IngestResult, normalize_company

_SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    company_id      INTEGER PRIMARY KEY,
    normalized_name TEXT    NOT NULL UNIQUE,
    display_name    TEXT    NOT NULL,
    last_checked    TEXT
);

CREATE TABLE IF NOT EXISTS connections (
    connection_id INTEGER PRIMARY KEY,
    company_id    INTEGER NOT NULL REFERENCES companies(company_id) ON DELETE CASCADE,
    name          TEXT,
    position      TEXT,
    mutual_friend TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id         INTEGER PRIMARY KEY,
    company_id     INTEGER REFERENCES companies(company_id),
    job_title      TEXT,
    job_url        TEXT NOT NULL UNIQUE,
    source         TEXT,
    match_rating   INTEGER,
    is_good_match  INTEGER,
    is_entry_level INTEGER,
    rationale      TEXT,
    suggested_angle TEXT,
    discovered_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_connections_company ON connections(company_id);
CREATE INDEX IF NOT EXISTS idx_jobs_company        ON jobs(company_id);
"""


# ---------------------------------------------------------------------------
# Connection / schema
# ---------------------------------------------------------------------------
def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open the single per-run connection, enabling FKs and ensuring schema."""
    db_path = Path(db_path) if db_path is not None else config.DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Sync companies + connections from an ingest run (regenerable, score-safe)
# ---------------------------------------------------------------------------
def sync_companies_and_connections(
    conn: sqlite3.Connection,
    result: IngestResult,
    aliases: dict[str, str] | None = None,
) -> dict[str, int]:
    """Refresh companies & connections from `result`; preserve all job scores.

    Steps:
      1. Upsert each current company by normalized_name (keeps stable company_id
         and existing last_checked).
      2. Wipe & re-insert connections (one row per intro path: name + one friend).
      3. For any company no longer produced by ingest, if the alias map says it
         merged into a current company, re-point its jobs there.
      4. Delete companies that are neither current nor referenced by a job.
    Returns counts for reporting.
    """
    aliases = aliases or {}
    cur = conn.cursor()
    groups = list(result.companies.values())

    # 1. Upsert current companies (preserve last_checked on conflict).
    for g in groups:
        cur.execute(
            """INSERT INTO companies (normalized_name, display_name)
                    VALUES (?, ?)
               ON CONFLICT(normalized_name)
                    DO UPDATE SET display_name = excluded.display_name""",
            (g.normalized_name, g.display_name),
        )

    # Map current normalized_name -> company_id.
    current_ids: dict[str, int] = {}
    for g in groups:
        row = cur.execute(
            "SELECT company_id FROM companies WHERE normalized_name = ?",
            (g.normalized_name,),
        ).fetchone()
        current_ids[g.normalized_name] = row["company_id"]

    # 2. Refresh connections wholesale (one row per intro path).
    cur.execute("DELETE FROM connections")
    conn_rows = 0
    for g in groups:
        cid = current_ids[g.normalized_name]
        for c in g.contacts:
            for friend in c.mutual_friends:
                cur.execute(
                    """INSERT INTO connections (company_id, name, position, mutual_friend)
                            VALUES (?, ?, ?, ?)""",
                    (cid, c.name, c.position_display, friend),
                )
                conn_rows += 1

    # 3 + 4. Handle companies that are no longer current: remap merged jobs, prune.
    remapped = pruned = 0
    db_companies = cur.execute(
        "SELECT company_id, normalized_name FROM companies"
    ).fetchall()
    for row in db_companies:
        nname, cid = row["normalized_name"], row["company_id"]
        if nname in current_ids:
            continue  # still current — keep
        # Did this company merge into a current one via the alias map?
        canonical = aliases.get(nname)
        target_id = current_ids.get(normalize_company(canonical)) if canonical else None
        if target_id and target_id != cid:
            cur.execute(
                "UPDATE jobs SET company_id = ? WHERE company_id = ?", (target_id, cid)
            )
            remapped += cur.rowcount
        # Prune only if no job still references it (never drop paid-for scores).
        still_referenced = cur.execute(
            "SELECT 1 FROM jobs WHERE company_id = ? LIMIT 1", (cid,)
        ).fetchone()
        if not still_referenced:
            cur.execute("DELETE FROM companies WHERE company_id = ?", (cid,))
            pruned += 1

    conn.commit()
    return {
        "companies": len(groups),
        "connections": conn_rows,
        "jobs_remapped": remapped,
        "companies_pruned": pruned,
    }


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
def get_company_id(conn: sqlite3.Connection, normalized_name: str) -> int | None:
    row = conn.execute(
        "SELECT company_id FROM companies WHERE normalized_name = ?", (normalized_name,)
    ).fetchone()
    return row["company_id"] if row else None


def ensure_company(conn: sqlite3.Connection, normalized_name: str, display_name: str) -> int:
    """Return a company_id, creating the row if absent.

    Job sources may surface employers nobody in your network connects you to
    (e.g. open new-grad roles from `newgrad.py`). Such companies don't come from
    the CSVs, so `sync_companies_and_connections` won't create them — but a job
    must reference a company. We create a bare row here; because it then has a
    job, future syncs won't prune it (pruning never drops a company with jobs).
    The report shows it with no contacts ("no connection yet").
    """
    cid = get_company_id(conn, normalized_name)
    if cid is not None:
        return cid
    cur = conn.execute(
        "INSERT INTO companies (normalized_name, display_name) VALUES (?, ?)",
        (normalized_name, display_name),
    )
    conn.commit()
    return cur.lastrowid


def set_last_checked(conn: sqlite3.Connection, company_id: int, when: str | None = None) -> None:
    conn.execute(
        "UPDATE companies SET last_checked = ? WHERE company_id = ?",
        (when or _utcnow_iso(), company_id),
    )
    conn.commit()


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if table not in {"companies", "connections", "jobs"}:
        raise ValueError(f"unknown table: {table}")
    return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


# ---------------------------------------------------------------------------
# Jobs — idempotency primitives (the LLM-cost gate lives here)
# ---------------------------------------------------------------------------
def get_existing_job_urls(conn: sqlite3.Connection) -> set[str]:
    """All known job URLs — check against this BEFORE scoring to skip LLM calls."""
    return {r["job_url"] for r in conn.execute("SELECT job_url FROM jobs")}


def job_exists(conn: sqlite3.Connection, job_url: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM jobs WHERE job_url = ? LIMIT 1", (job_url,)).fetchone()
        is not None
    )


def insert_job(
    conn: sqlite3.Connection,
    company_id: int,
    *,
    job_title: str,
    job_url: str,
    source: str,
    match_rating: int | None = None,
    is_good_match: bool | None = None,
    is_entry_level: bool | None = None,
    rationale: str | None = None,
    suggested_angle: str | None = None,
    discovered_at: str | None = None,
) -> int | None:
    """Insert a scored job. Idempotent on job_url (INSERT OR IGNORE).

    Returns the new job_id, or None if a row with this job_url already existed
    (in which case nothing is overwritten — we never re-pay for a score).
    """
    cur = conn.execute(
        """INSERT OR IGNORE INTO jobs
               (company_id, job_title, job_url, source, match_rating,
                is_good_match, is_entry_level, rationale, suggested_angle, discovered_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            company_id,
            job_title,
            job_url,
            source,
            match_rating,
            None if is_good_match is None else int(is_good_match),
            None if is_entry_level is None else int(is_entry_level),
            rationale,
            suggested_angle,
            discovered_at or _utcnow_iso(),
        ),
    )
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


def get_job(conn: sqlite3.Connection, job_url: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE job_url = ?", (job_url,)).fetchone()
