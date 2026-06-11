"""Step 7: render the final report of qualifying matches.

A match qualifies when is_entry_level AND is_good_match AND
match_rating >= config.MIN_MATCH_RATING. For each, we show the role and every
connection inside that company (with intro paths merged per person), so you can
pick who to ask. Reads the DB only — no external calls.
"""
from __future__ import annotations

import sqlite3
from collections import OrderedDict
from pathlib import Path

import config


def _via(friends: list[str]) -> str:
    if not friends:
        return "?"
    if len(friends) == 1:
        return friends[0]
    return ", ".join(friends[:-1]) + " and " + friends[-1]


def _company_contacts(conn: sqlite3.Connection, company_id: int) -> list[dict]:
    """Connections for a company, merged per person (dedup intro paths)."""
    rows = conn.execute(
        "SELECT name, position, mutual_friend FROM connections WHERE company_id = ?",
        (company_id,),
    ).fetchall()
    people: "OrderedDict[str, dict]" = OrderedDict()
    for r in rows:
        name = (r["name"] or "").strip()
        p = people.setdefault(name.lower(), {"name": name, "positions": [], "friends": []})
        pos = (r["position"] or "").strip()
        fr = (r["mutual_friend"] or "").strip()
        if pos and pos not in p["positions"]:
            p["positions"].append(pos)
        if fr and fr not in p["friends"]:
            p["friends"].append(fr)
    out = list(people.values())
    # Most-connected people first (strongest intro signal).
    out.sort(key=lambda p: (-len(p["friends"]), p["name"].lower()))
    return out


def build_report(conn: sqlite3.Connection) -> tuple[str, int]:
    """Return (markdown, n_matches) for all qualifying jobs."""
    matches = conn.execute(
        """SELECT j.company_id, j.job_title, j.job_url, j.match_rating,
                  j.rationale, j.suggested_angle, c.display_name
             FROM jobs j JOIN companies c USING (company_id)
            WHERE j.is_entry_level = 1 AND j.is_good_match = 1
              AND j.match_rating >= ?
         ORDER BY j.match_rating DESC, c.display_name, j.job_title""",
        (config.MIN_MATCH_RATING,),
    ).fetchall()

    blocks: list[str] = [f"# Referral job matches ({len(matches)})", ""]
    for m in matches:
        contacts = _company_contacts(conn, m["company_id"])
        blocks.append(f"🎯 MATCH — {m['display_name']} | {m['match_rating']}/10")
        blocks.append(f"Role: {m['job_title']}")
        blocks.append(f"Link: {m['job_url']}")
        blocks.append(f"Why it fits: {m['rationale']}")
        blocks.append(f"Angle to use: {m['suggested_angle']}")
        blocks.append(f"Who can intro you ({len(contacts)}):")
        if not contacts:
            blocks.append("  - (no connection yet — target company; cold apply or find a warm intro)")
        for c in contacts:
            pos = f" — {' / '.join(c['positions'])}" if c["positions"] else ""
            blocks.append(f"  - {c['name'] or '(no name)'}{pos}  (via {_via(c['friends'])})")
        blocks.append("")
    return "\n".join(blocks), len(matches)


def write_report(conn: sqlite3.Connection, path: Path | None = None) -> tuple[Path, int]:
    path = Path(path) if path is not None else config.REPORT_PATH
    md, n = build_report(conn)
    path.write_text(md, encoding="utf-8")
    return path, n
