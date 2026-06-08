"""Orchestrator CLI for the referral-driven job search tool.

Build status:
  [x] step 1  project scaffold
  [x] step 2  CSV ingestion + company grouping  (`--dry-run`)
  [x] step 3  SQLite storage  (default run persists companies + connections)
  [~] step 6a prioritization/tiering  (`--shortlist [--tier] [--limit N]`)
  [ ] step 4  ATS job fetchers (Greenhouse / Lever / Ashby)
  [ ] step 5  Vertex/Gemini fit scoring
  [ ] step 6b SerpApi fallback
  [ ] step 7  report + rate limiting + idempotency

Until the later steps land, only `--dry-run` does real work (local, no
external calls, no cost). Running without `--dry-run` prints what's not wired
up yet rather than pretending to do it.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

import config
import db
from ingest import IngestResult, find_possible_duplicates, ingest_folder, load_aliases
from prioritize import CompanyPriority, prioritize

load_dotenv()  # load .env if present; harmless if absent


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="Referral-driven job search (local-only). See README.md.",
    )
    p.add_argument("--csv-dir", default=str(config.CSV_DIR),
                   help="Folder of friends' Connections.csv exports (one per friend). "
                        f"Default: {config.CSV_DIR}")
    p.add_argument("--limit", type=int, default=None,
                   help="Process only the top-N highest-value companies "
                        "(ranked by contact count). In --dry-run, limits how many are shown.")
    p.add_argument("--tier", action="store_true",
                   help="Restrict to niche-matching companies (pharma/health/AI-ML). "
                        "Applies to --shortlist.")
    p.add_argument("--shortlist", action="store_true",
                   help="Print companies ranked by contacts + niche fit, then exit. "
                        "No database write, no external calls, no cost.")
    p.add_argument("--source", default="greenhouse,lever,ashby",
                   help="(steps 4/6) Comma-separated job sources to query. Not yet wired up.")
    p.add_argument("--db", default=str(config.DB_PATH),
                   help=f"SQLite database file. Default: {config.DB_PATH}")
    p.add_argument("--dry-run", action="store_true",
                   help="Ingest CSVs and print the company->contacts map only. "
                        "No database write, no external calls, no cost.")
    return p


def _rank_companies(result: IngestResult):
    """Companies sorted by (contact count desc, then display name)."""
    return sorted(
        result.companies.values(),
        key=lambda g: (-len(g.contacts), g.display_name.lower()),
    )


def print_dry_run(result: IngestResult, limit: int | None) -> None:
    ranked = _rank_companies(result)
    # How many people each friend can introduce you to (a person reachable via
    # two friends counts toward both — this is per-friend reach, not a partition).
    friend_counts = Counter(
        f for g in result.companies.values() for c in g.contacts for f in c.mutual_friends
    )

    print("=" * 70)
    print("DRY RUN — CSV ingestion + company grouping (no external calls)")
    print("=" * 70)

    # --- friends / files ---
    print(f"\nFriends ingested: {len(result.files_ok)}")
    for friend in sorted(friend_counts, key=lambda f: (-friend_counts[f], f.lower())):
        print(f"  - {friend}: {friend_counts[friend]} connections")
    if result.files_skipped:
        print("\nSkipped files:")
        for name, reason in result.files_skipped:
            print(f"  - {name}: {reason}")

    # --- totals ---
    multi_path = sum(
        1 for g in result.companies.values() for c in g.contacts if len(c.mutual_friends) > 1
    )
    print(f"\nRows read across files : {result.rows_read}")
    print(f"Dropped (no company)   : {result.rows_dropped_no_company}")
    print(f"Unique contacts        : {result.total_contacts}")
    if multi_path:
        print(f"  reachable via 2+ friends: {multi_path}  (your strongest intro targets)")
    print(f"Unique companies       : {len(result.companies)}")

    shown = ranked[:limit] if limit else ranked
    if limit and limit < len(ranked):
        print(f"\n(Showing top {limit} of {len(ranked)} companies — use --limit to change.)")

    # --- leaderboard ---
    print("\n" + "-" * 70)
    print(f"{'#':>3}  {'contacts':>8}  {'friends':>7}  company")
    print("-" * 70)
    for i, g in enumerate(shown, 1):
        n_friends = len({f for c in g.contacts for f in c.mutual_friends})
        print(f"{i:>3}  {len(g.contacts):>8}  {n_friends:>7}  {g.display_name}")

    # --- possible duplicate companies (suggestion only) ---
    dups = find_possible_duplicates(result)
    if dups:
        print("\n" + "-" * 70)
        print(f"POSSIBLE DUPLICATE COMPANIES ({len(dups)}) — these may be the same employer.")
        print(f"To merge, add entries to {config.ALIASES_PATH.name} (variant -> canonical):")
        print("-" * 70)
        for d in dups:
            print(f"  ? {d.display_a!r}  <->  {d.display_b!r}   ({d.reason})")
        # Ready-to-paste starter: map each second name to the first (edit before saving).
        snippet = {d.display_b: d.display_a for d in dups}
        print("\n  Starter snippet for company_aliases.json (review/edit, then save):")
        for line in json.dumps(snippet, indent=2, ensure_ascii=False).splitlines():
            print("    " + line)

    # --- detail: company -> contacts ---
    print("\n" + "=" * 70)
    print("COMPANY -> CONTACTS")
    print("=" * 70)
    for g in shown:
        print(f"\n{g.display_name}  ({len(g.contacts)} contact"
              f"{'s' if len(g.contacts) != 1 else ''})")
        # Multi-intro people first — they're the strongest signal.
        for c in sorted(g.contacts, key=lambda c: (-len(c.mutual_friends), c.name.lower())):
            pos = f" — {c.position_display}" if c.positions else ""
            print(f"    - {c.name or '(no name)'}{pos}  (via {c.via_display})")
    print()


def print_shortlist(result: IngestResult, tier: bool = False, limit: int | None = None) -> None:
    ranked = prioritize(result, tier=tier)
    total = len(ranked)
    niche_total = sum(1 for it in ranked if it.is_niche)
    if limit is None:
        show_n = min(40, total)
    elif limit <= 0:
        show_n = total
    else:
        show_n = min(limit, total)
    shown = ranked[:show_n]

    print("=" * 78)
    print("PRIORITIZED SHORTLIST" + ("  — niche-matching companies only (--tier)" if tier else ""))
    print("=" * 78)
    print("Ranked by: contacts (unique people), then intro paths, then niche fit.")
    if not tier:
        print(f"Niche-matching (pharma/health/biotech/clinical/AI-ML): {niche_total} of {total}."
              "  Add --tier to show only those.")
    print(f"Showing {len(shown)} of {total}."
          + ("" if (limit is not None and limit <= 0) else "  (--limit N, or --limit 0 for all)"))
    print("-" * 78)
    print(f"{'#':>3} {'★':1} {'ppl':>4} {'paths':>5}  {'niche keywords':<26}  company")
    print("-" * 78)
    for i, it in enumerate(shown, 1):
        star = "★" if it.is_niche else " "
        kws = ", ".join(it.niche_hits)
        if len(kws) > 26:
            kws = kws[:25] + "…"
        print(f"{i:>3} {star} {it.contacts:>4} {it.intro_paths:>5}  {kws:<26}  {it.display_name}")
    print("-" * 78)
    print("★ = niche match (from company name + contacts' job titles)")
    print()


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    csv_dir = Path(args.csv_dir)
    if not csv_dir.exists():
        print(f"error: CSV directory not found: {csv_dir}", file=sys.stderr)
        print("       Create it and drop one Connections.csv per friend inside.", file=sys.stderr)
        return 2

    aliases = load_aliases(config.ALIASES_PATH)
    result = ingest_folder(csv_dir, aliases=aliases)

    if not result.files_ok and not result.files_skipped:
        print(f"No .csv files found in {csv_dir}.", file=sys.stderr)
        print("Drop one LinkedIn Connections.csv export per friend there "
              "(named like Alice.csv), then re-run.", file=sys.stderr)
        return 1

    if args.shortlist:
        print_shortlist(result, tier=args.tier, limit=args.limit)
        return 0

    if args.dry_run:
        print_dry_run(result, args.limit)
        return 0

    # Step 3: persist ingestion to SQLite (local, no external calls, no cost).
    conn = db.connect(args.db)
    try:
        stats = db.sync_companies_and_connections(conn, result, aliases)
        existing_jobs = db.count_rows(conn, "jobs")
    finally:
        conn.close()

    print("=" * 70)
    print(f"STORED to {args.db}")
    print("=" * 70)
    print(f"Companies     : {stats['companies']}")
    print(f"Connections   : {stats['connections']}  (one row per intro path)")
    print(f"Jobs on record: {existing_jobs}  (scored jobs are preserved across runs)")
    if stats["jobs_remapped"]:
        print(f"Jobs re-pointed to merged companies: {stats['jobs_remapped']} (no re-scoring)")
    if stats["companies_pruned"]:
        print(f"Stale companies pruned: {stats['companies_pruned']}")
    print("-" * 70)
    print("Companies & connections regenerate every run from your CSVs + alias map,")
    print("so editing config/company_aliases.json and re-running only ever cleans")
    print("the data. Next up (not yet wired): job discovery (step 4), LLM scoring")
    print("(step 5). Use --dry-run for the full company->contacts preview.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
