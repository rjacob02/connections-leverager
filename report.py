"""Step 7: render the final report of qualifying matches.

A match qualifies when is_entry_level AND is_good_match AND
match_rating >= config.MIN_MATCH_RATING. The report leads with WARM matches
(companies where you have a connection — show every intro path so you can pick
who to ask), then COLD matches (no connection — apply directly). Near-identical
postings (same company + title, e.g. one role listed across many locations) are
collapsed into one entry that lists every link. Reads the DB only — no calls.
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


def _collapse(matches: list[sqlite3.Row]) -> list[dict]:
    """Collapse near-identical postings (same company + title) into one entry.

    The new-grad feed lists a single role across many locations as separate
    rows; we keep one entry per (company, title), carry the best rating and its
    rationale/angle, and gather every link.
    """
    groups: "OrderedDict[tuple, dict]" = OrderedDict()
    for m in matches:
        key = (m["company_id"], (m["job_title"] or "").strip().lower())
        g = groups.get(key)
        if g is None:
            groups[key] = {
                "company_id": m["company_id"], "display_name": m["display_name"],
                "title": m["job_title"], "rating": m["match_rating"],
                "rationale": m["rationale"], "suggested_angle": m["suggested_angle"],
                "urls": [m["job_url"]],
            }
        else:
            g["urls"].append(m["job_url"])
            if m["match_rating"] > g["rating"]:   # keep the strongest posting's text
                g["rating"] = m["match_rating"]
                g["rationale"] = m["rationale"]
                g["suggested_angle"] = m["suggested_angle"]
    return list(groups.values())


def _render_entry(conn: sqlite3.Connection, e: dict, warm: bool) -> list[str]:
    n_urls = len(e["urls"])
    out = [f"🎯 MATCH — {e['display_name']} | {e['rating']}/10"]
    out.append(f"Role: {e['title']}" + (f"  ({n_urls} postings)" if n_urls > 1 else ""))
    if n_urls == 1:
        out.append(f"Link: {e['urls'][0]}")
    else:
        out.append("Links:")
        out += [f"  - {u}" for u in e["urls"]]
    out.append(f"Why it fits: {e['rationale']}")
    out.append(f"Angle to use: {e['suggested_angle']}")
    if warm:
        contacts = _company_contacts(conn, e["company_id"])
        out.append(f"Who can intro you ({len(contacts)}):")
        for c in contacts:
            pos = f" — {' / '.join(c['positions'])}" if c["positions"] else ""
            out.append(f"  - {c['name'] or '(no name)'}{pos}  (via {_via(c['friends'])})")
    else:
        out.append("Who can intro you: none yet — apply directly or find a warm intro.")
    out.append("")
    return out


def build_report(conn: sqlite3.Connection) -> tuple[str, int]:
    """Return (markdown, n_entries) for all qualifying jobs, warm-first."""
    matches = conn.execute(
        """SELECT j.company_id, j.job_title, j.job_url, j.match_rating,
                  j.rationale, j.suggested_angle, c.display_name,
                  (SELECT COUNT(DISTINCT cn.name) FROM connections cn
                    WHERE cn.company_id = j.company_id) AS n_contacts
             FROM jobs j JOIN companies c USING (company_id)
            WHERE j.is_entry_level = 1 AND j.is_good_match = 1
              AND j.match_rating >= ?
         ORDER BY j.match_rating DESC, c.display_name, j.job_title""",
        (config.MIN_MATCH_RATING,),
    ).fetchall()

    # contact count is per-company, so it's identical across a company's rows.
    contacts_by_company = {m["company_id"]: m["n_contacts"] for m in matches}
    entries = _collapse(matches)
    for e in entries:
        e["contacts"] = contacts_by_company.get(e["company_id"], 0)

    warm = sorted([e for e in entries if e["contacts"] > 0],
                  key=lambda e: (-e["rating"], -e["contacts"], e["display_name"].lower()))
    cold = sorted([e for e in entries if e["contacts"] == 0],
                  key=lambda e: (-e["rating"], e["display_name"].lower()))

    blocks: list[str] = [f"# Referral job matches ({len(entries)})", ""]
    blocks.append(f"## 🔥 Warm — you have a referral ({len(warm)})")
    blocks.append("")
    for e in warm:
        blocks += _render_entry(conn, e, warm=True)
    blocks.append(f"## ❄️ Cold — apply directly, no connection yet ({len(cold)})")
    blocks.append("")
    for e in cold:
        blocks += _render_entry(conn, e, warm=False)
    return "\n".join(blocks), len(entries)


def write_report(conn: sqlite3.Connection, path: Path | None = None) -> tuple[Path, int]:
    path = Path(path) if path is not None else config.REPORT_PATH
    md, n = build_report(conn)
    path.write_text(md, encoding="utf-8")
    return path, n
