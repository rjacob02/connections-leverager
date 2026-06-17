"""Export qualifying matches to a CSV application tracker.

Additive utility — it does NOT touch report.md or any scoring/report logic. It
reads the same qualifying jobs from the DB and reuses report.py's de-dup and
contact helpers so the CSV matches report.md exactly, then adds blank Status /
Applied Date / Notes columns for tracking. Re-run anytime after `--score`/`--report`:

    venv/bin/python export_csv.py            # -> report.csv
    venv/bin/python export_csv.py out.csv    # custom path
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import config
import db
import report as report_mod

CSV_PATH = config.PROJECT_ROOT / "report.csv"

COLUMNS = [
    "Status", "Applied Date", "Notes", "Rating", "Company", "Role",
    "Intro Paths", "Link", "All Links", "Postings", "Why It Fits", "Angle",
    "Tier", "Contacts",
]


def _intro_paths(conn, company_id: int) -> str:
    """One '• Name — position (via Alice and Bob)' per line (newline-separated).

    Newlines render as a clean vertical list in a wrapped Sheet/CSV cell, instead
    of one long run-on line.
    """
    lines = []
    for c in report_mod._company_contacts(conn, company_id):
        pos = f" — {' / '.join(c['positions'])}" if c["positions"] else ""
        lines.append(f"• {c['name'] or '(no name)'}{pos} (via {report_mod._via(c['friends'])})")
    return "\n".join(lines)


def build_rows(conn) -> list[dict]:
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

    contacts_by_company = {m["company_id"]: m["n_contacts"] for m in matches}
    entries = report_mod._collapse(matches)
    for e in entries:
        e["contacts"] = contacts_by_company.get(e["company_id"], 0)

    # Same ordering as report.md: warm (referral) first, then cold; rating desc.
    warm = sorted([e for e in entries if e["contacts"] > 0],
                  key=lambda e: (-e["rating"], -e["contacts"], e["display_name"].lower()))
    cold = sorted([e for e in entries if e["contacts"] == 0],
                  key=lambda e: (-e["rating"], e["display_name"].lower()))

    rows = []
    for tier, group in (("Warm", warm), ("Cold", cold)):
        for e in group:
            rows.append({
                "Status": "", "Applied Date": "", "Tier": tier,
                "Rating": f"{e['rating']}/10", "Contacts": e["contacts"],
                "Company": e["display_name"], "Role": e["title"],
                "Intro Paths": _intro_paths(conn, e["company_id"]) if e["contacts"] else "",
                "Link": e["urls"][0], "All Links": " ; ".join(e["urls"]),
                "Postings": len(e["urls"]), "Why It Fits": e["rationale"],
                "Angle": e["suggested_angle"], "Notes": "",
            })
    return rows


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out = Path(argv[0]) if argv else CSV_PATH
    conn = db.connect()
    try:
        rows = build_rows(conn)
    finally:
        conn.close()
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, quoting=csv.QUOTE_ALL)
        w.writeheader()
        w.writerows(rows)
    warm = sum(1 for r in rows if r["Tier"] == "Warm")
    print(f"Wrote {len(rows)} matches ({warm} warm, {len(rows) - warm} cold) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
