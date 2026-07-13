"""Orchestrator CLI for the referral-driven job search tool.

Pipeline (all stages complete, SQLite-backed and idempotent):
  ingest CSVs (--dry-run) -> prioritize (--shortlist) -> find jobs via SerpApi
  (--find-jobs, resumable) or the free new-grad feed (--find-newgrad) -> score
  with Gemini (--score) -> report (--report).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # before importing config, so config.GCP_* / keys see .env

import config
import db
import jobs
import report as report_mod
import scorer
from ingest import (IngestResult, add_target_companies, find_possible_duplicates,
                    ingest_folder, load_aliases, load_target_companies,
                    resolve_company)
from prioritize import prioritize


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
    p.add_argument("--find-jobs", action="store_true",
                   help="Search SerpApi Google Jobs for the prioritized companies, "
                        "entry-level pre-filter, and cache candidates for scoring. "
                        "SPENDS SerpApi SEARCHES (needs SERPAPI_KEY in .env). No LLM.")
    p.add_argument("--find-newgrad", action="store_true",
                   help="Pull active US new-grad roles from the (free) "
                        "SimplifyJobs/New-Grad-Positions GitHub feed and cache them "
                        "for scoring. No API key, no SerpApi spend. No LLM.")
    p.add_argument("--newgrad-days", type=int, default=60,
                   help="For --find-newgrad: keep only roles posted within the last "
                        "N days (the feed is a ~12-month archive). 0 = no cutoff. "
                        "Default: 60.")
    p.add_argument("--companies", default=None,
                   help="Comma-separated extra companies to target even without a "
                        "connection (merged with config/target_companies.json).")
    p.add_argument("--prefilter", action="store_true",
                   help="Apply the cheap senior-title pre-filter before caching. "
                        "Default off: send all at-company postings to the LLM to judge.")
    p.add_argument("--fresh", action="store_true",
                   help="Start --find-jobs over, ignoring any resumable cache "
                        "(re-searches everything). Default resumes where it left off.")
    p.add_argument("--score", action="store_true",
                   help="Score cached candidates with Gemini (Vertex AI) and store "
                        "results. COSTS LLM CALLS (needs gcloud ADC + GCP_PROJECT). "
                        "Idempotent: only net-new job URLs are scored.")
    p.add_argument("--network-only", action="store_true",
                   help="With --score: only score candidates at companies where you "
                        "have a connection (skip connection-less employers for now). "
                        "Lets you get referral matches before scoring the long tail.")
    p.add_argument("--ground", action="store_true",
                   help="With --score: attach the Vertex URL Context tool so Gemini "
                        "READS each real posting URL before judging (fixes title-only "
                        "feeds). Slower + more GCP tokens, but far more accurate.")
    p.add_argument("--report", action="store_true",
                   help="Write report.md of qualifying matches from the DB. "
                        "Local only, no cost.")
    p.add_argument("--sheets", action="store_true",
                   help="With --report: also sync matches to a Google Sheet "
                        "(merge-safe; needs GSHEET_ID in .env + Sheets ADC scope). "
                        "See gsheets.py.")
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


def _load_cache(path: Path):
    """Return (searched_keys:set, candidates:list) from the cache; resilient to
    the legacy flat-list format and missing/corrupt files."""
    if not path.exists():
        return set(), []
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (json.JSONDecodeError, OSError):
        return set(), []
    if isinstance(data, dict):
        return set(data.get("searched", [])), list(data.get("candidates", []))
    if isinstance(data, list):           # legacy: just candidates, nothing searched
        return set(), list(data)
    return set(), []


def _save_cache(path: Path, searched: set, candidates: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"searched": sorted(searched), "candidates": candidates},
                               indent=2, ensure_ascii=False), encoding="utf-8")


def run_find_jobs(result: IngestResult, aliases: dict, args) -> int:
    """Search SerpApi for prioritized companies; cache entry-level candidates.

    SPENDS SerpApi searches (live calls). Does NOT call the LLM or write the
    jobs table — it writes a cache for the scoring step to consume so searches
    aren't re-spent.
    """
    api_key = os.getenv("SERPAPI_KEY")
    if not api_key:
        print("error: SERPAPI_KEY not set. Add it to .env (see .env.example).", file=sys.stderr)
        return 2

    families = config.ROLE_FAMILIES
    per_company = max(1, len(families))
    ranked = [it for it in prioritize(result, tier=False)
              if it.normalized_name not in config.NON_EMPLOYERS]
    if args.tier:   # niche only, but never drop user target companies
        ranked = [it for it in ranked
                  if it.is_niche or it.normalized_name in result.targets]
    # Put user target companies first so --limit / the budget cap never cut them.
    tgt = [it for it in ranked if it.normalized_name in result.targets]
    rest = [it for it in ranked if it.normalized_name not in result.targets]
    ranked = tgt + rest

    # Resume: skip companies already searched in a prior (possibly interrupted) run.
    searched, candidates = (set(), []) if args.fresh else _load_cache(config.SERPAPI_CACHE_PATH)
    already = len(searched)
    pending = [it for it in ranked if it.normalized_name not in searched]

    if args.limit is None or args.limit <= 0:
        n = len(pending)
    else:
        n = min(args.limit, len(pending))
    budget_companies = config.SERPAPI_MAX_PER_RUN // per_company
    capped = n > budget_companies
    n = min(n, budget_companies)
    to_process = pending[:n]

    planned = n * per_company
    eta_min = round(planned * config.SERPAPI_MIN_INTERVAL_S / 60)
    print("=" * 78)
    print(f"FIND JOBS via SerpApi — {n} companies"
          + (" (niche + targets)" if args.tier else "") + f" x {per_company} role families "
          f"= {planned} searches (~{eta_min} min, ~18s each).")
    if already:
        print(f"Resuming: {already} companies already searched; {len(pending)} remaining.")
    if tgt:
        print(f"Including {len(tgt)} target company(ies) regardless of connections.")
    if capped:
        print(f"NOTE: capped at {budget_companies} companies/run by SERPAPI_MAX_PER_RUN"
              f"={config.SERPAPI_MAX_PER_RUN}. Re-run to continue.")
    print("Pre-filter: " + ("light senior-title filter ON" if args.prefilter
                            else "OFF — the LLM judges entry-level"))
    print("Only company name + role keywords + location are sent to SerpApi.")
    print("=" * 78)

    conn = db.connect(args.db)
    existing = db.get_existing_job_urls(conn)
    conn.close()
    cached_urls = {c.get("url") for c in candidates}

    raw_total = atco_total = new_total = searches = 0
    try:
        for i, it in enumerate(to_process, 1):
            postings = jobs.search_company(it.display_name, api_key)
            searches += per_company
            # Keep only postings actually AT this company (drop cross-company noise).
            atco = [p for p in postings
                    if jobs.same_employer(it.normalized_name, p.employer, aliases)]
            kept = ([p for p in atco if jobs.is_plausibly_entry_level(p.title, p.description)]
                    if args.prefilter else atco)
            fresh = [p for p in kept if p.url not in existing and p.url not in cached_urls]
            raw_total += len(postings)
            atco_total += len(atco)
            new_total += len(fresh)
            for p in fresh:
                d = p.to_dict()
                d["company_normalized"] = it.normalized_name
                candidates.append(d)
                cached_urls.add(p.url)
            searched.add(it.normalized_name)
            _save_cache(config.SERPAPI_CACHE_PATH, searched, candidates)  # durable each step
            tag = "*" if it.normalized_name in result.targets else " "
            print(f"[{i:>3}/{n}] {tag} {it.display_name:<28} raw {len(postings):>2} | "
                  f"at-co {len(atco):>2} | new {len(fresh):>2}", flush=True)
    except jobs.SerpApiError as e:
        print(f"\nSerpApi error after {searches} searches: {e}", file=sys.stderr)
        print("Progress saved; re-run to resume.", file=sys.stderr)

    _save_cache(config.SERPAPI_CACHE_PATH, searched, candidates)

    print("-" * 78)
    print(f"Searches spent this run   : {searches}")
    print(f"Raw postings              : {raw_total}")
    print(f"At this company           : {atco_total}  (dropped {raw_total - atco_total} cross-company)")
    print(f"Candidates cached (total) : {len(candidates)}  -> {config.SERPAPI_CACHE_PATH}")
    print(f"Companies searched (total): {len(searched)}")
    print("Next: --score reads this cache, rates each with Gemini, stores results.")
    return 0


def run_find_newgrad(result: IngestResult, aliases: dict, args) -> int:
    """Pull active US new-grad roles from the free GitHub feed; cache for scoring.

    No API key and no SerpApi spend — just a download of a public file. Appends
    net-new postings (deduped by URL against the DB and the existing cache) to
    the same candidate cache `--score` reads. Re-running is safe and idempotent.
    Postings at companies in your network are ordered first, so `--limit` keeps
    the highest-value ones.
    """
    import newgrad

    print("=" * 78)
    print(f"FIND NEW-GRAD JOBS — downloading {newgrad.LISTINGS_URL}")
    print("Free source: only a public file is downloaded; no connection data leaves the machine.")
    print("=" * 78)
    try:
        listings = newgrad.fetch_listings()
    except Exception as e:   # noqa: BLE001 — network/parse errors all abort the same way
        print(f"error: could not fetch listings: {e}", file=sys.stderr)
        return 2

    max_age = args.newgrad_days if args.newgrad_days and args.newgrad_days > 0 else None
    postings = newgrad.active_us_postings(listings, max_age_days=max_age)
    window = f"posted within last {max_age} days" if max_age else "no age cutoff (full archive)"
    print(f"Recency: {window}.  (Tune with --newgrad-days N; 0 = no cutoff.)")

    # Resolve each posting's employer to a normalized key, and note whether it's
    # in your network (so network roles sort first and we can report the overlap).
    in_network = {g.normalized_name for g in result.companies.values()}
    enriched = []
    for p in postings:
        resolved = resolve_company(p.employer, aliases)
        if resolved is None:
            continue
        norm, display, _ = resolved
        enriched.append((p, norm, display, norm in in_network))
    enriched.sort(key=lambda t: (not t[3], t[0].title.lower()))   # network companies first

    conn = db.connect(args.db)
    existing = db.get_existing_job_urls(conn)
    conn.close()
    searched, candidates = _load_cache(config.SERPAPI_CACHE_PATH)
    cached_urls = {c.get("url") for c in candidates}

    network_hits = sum(1 for _, _, _, isnet in enriched if isnet)
    limit = args.limit if (args.limit and args.limit > 0) else None
    considered = new_cached = new_network = 0
    for p, norm, display, isnet in enriched:
        if limit is not None and considered >= limit:
            break
        considered += 1   # counts toward the cap whether new or already-known
        if p.url in existing or p.url in cached_urls:
            continue
        d = p.to_dict()
        d["company"] = display          # canonical display for the report
        d["company_normalized"] = norm
        candidates.append(d)
        cached_urls.add(p.url)
        new_cached += 1
        new_network += 1 if isnet else 0

    _save_cache(config.SERPAPI_CACHE_PATH, searched, candidates)

    print(f"Active US new-grad roles in feed : {len(postings)}")
    print(f"  ...at companies in your network : {network_hits}")
    if limit is not None:
        print(f"Capped to top {limit} (network roles first) by --limit.")
    print(f"New candidates cached this run   : {new_cached}  ({new_network} at network companies)")
    print(f"Total candidates in cache        : {len(candidates)}  -> {config.SERPAPI_CACHE_PATH}")
    print("Next: --score reads this cache, rates each with Gemini, stores results.")
    return 0


def run_score(result: IngestResult, aliases: dict, args) -> int:
    """Score cached candidates with the configured LLM and store them.

    COSTS LLM CALLS. Idempotent: skips job URLs already in the DB (already
    scored), so re-runs only pay for net-new postings.
    """
    project = os.getenv("GCP_PROJECT") or config.GCP_PROJECT
    if not project:
        print("error: GCP_PROJECT not set. Run `gcloud auth application-default login`, "
              "set the project, and put GCP_PROJECT in .env.", file=sys.stderr)
        return 2
    if not config.SERPAPI_CACHE_PATH.exists():
        print(f"error: no candidate cache at {config.SERPAPI_CACHE_PATH}. "
              "Run --find-jobs first.", file=sys.stderr)
        return 2

    provider = (config.SCORER_PROVIDER or "gemini").lower()
    model_name = config.CLAUDE_MODEL if provider == "claude" else config.GEMINI_MODEL

    _, candidates = _load_cache(config.SERPAPI_CACHE_PATH)
    conn = db.connect(args.db)
    db.sync_companies_and_connections(conn, result, aliases)   # ensure company rows
    existing = db.get_existing_job_urls(conn)

    try:
        generate = scorer.build_generate(grounded=args.ground, provider=provider)
    except scorer.ScorerError as e:
        print(f"error: could not init Vertex client: {e}", file=sys.stderr)
        conn.close()
        return 2

    todo = [c for c in candidates if c["url"] not in existing]
    if args.network_only:
        # Companies with a real connection (target companies added without any
        # contact are excluded — "network" means someone can actually intro you).
        in_network = {g.normalized_name for g in result.companies.values() if g.contacts}
        before = len(todo)
        todo = [c for c in todo if c.get("company_normalized") in in_network]
        print(f"--network-only: scoring {len(todo)} of {before} net-new candidates "
              f"(at companies where you have a connection).")
    print("=" * 78)
    print(f"SCORING {len(todo)} new candidates with {model_name} ({provider}) "
          f"({len(candidates) - len(todo)} cached candidate(s) skipped).")
    if args.ground:
        if provider == "claude":
            print("GROUNDED: fetching each posting's text locally (Claude on Vertex "
                  "has no URL Context tool).")
        else:
            print("GROUNDED: reading each posting URL via the Vertex URL Context tool.")
    print("=" * 78)

    scored = good = errors = 0
    for i, c in enumerate(todo, 1):
        norm = c.get("company_normalized", "")
        if not norm:
            continue
        # Create a bare company row if this employer isn't in your network (e.g.
        # an open new-grad role). It'll show in the report as "no connection yet".
        cid = db.ensure_company(conn, norm, c.get("company", norm))
        # Grounding differs by provider: Gemini reads the URL via URL Context (pass
        # the url through); Claude can't, so we fetch the text and pass it as the
        # description (only when the cached candidate has none, e.g. new-grad roles).
        desc = c.get("description", "")
        url_for_prompt = None
        if args.ground:
            if provider == "claude":
                if not desc:
                    desc = scorer.fetch_posting_text(c["url"])
            else:
                url_for_prompt = c.get("url")
        try:
            fs = scorer.score_job(c["company"], c["title"], desc,
                                  c.get("location", ""), generate, url=url_for_prompt)
        except scorer.ScorerError as e:
            errors += 1
            print(f"[{i:>3}/{len(todo)}] {c['title'][:40]:<40} ERROR: {e}", flush=True)
            continue
        db.insert_job(conn, cid, job_title=c["title"], job_url=c["url"],
                      source=c.get("source", "serpapi"), match_rating=fs.match_rating,
                      is_good_match=fs.is_good_fit, is_entry_level=fs.is_entry_level,
                      rationale=fs.rationale, suggested_angle=fs.suggested_angle)
        existing.add(c["url"])
        scored += 1
        flag = "★ MATCH" if fs.qualifies else "       "
        if fs.qualifies:
            good += 1
        print(f"[{i:>3}/{len(todo)}] {flag} {fs.match_rating:>2}/10 "
              f"{c['company'][:14]:<14} {c['title'][:38]}", flush=True)

    conn.close()
    print("-" * 78)
    print(f"Scored {scored} | qualifying matches (>= {config.MIN_MATCH_RATING}/10, "
          f"entry-level, good fit): {good} | errors: {errors}")
    print("Run `--report` to write report.md.")
    return 0


def run_report(args) -> int:
    conn = db.connect(args.db)
    try:
        path, n = report_mod.write_report(conn)
        md, _ = report_mod.build_report(conn)
        print(md)
        print("-" * 78)
        print(f"Wrote {n} match(es) to {path}")

        if args.sheets:   # best-effort: never let a Sheets hiccup fail the report
            import gsheets
            try:
                s = gsheets.sync_all(
                    conn, os.getenv("GSHEET_ID"),
                    sa_key=os.getenv("GSHEET_SA_KEY"),
                    impersonate=os.getenv("GSHEET_SA_IMPERSONATE"),
                    matches_tab=os.getenv("GSHEET_TAB", "Matches"))
                url = f"https://docs.google.com/spreadsheets/d/{s['sheet_id']}/edit"
                helpers = ", ".join(f"{f} {c}" for f, c in s["helpers"].items())
                print(f"Synced to Google Sheet -> {url}")
                print(f"  Matches {s['matches']} | {helpers} | Cold {s['cold']}")
            except gsheets.SheetsError as e:
                print(f"Sheets sync skipped: {e}", file=sys.stderr)
    finally:
        conn.close()
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    # Report reads the DB only — no CSVs/ingest needed.
    if args.report:
        return run_report(args)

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

    # Inject user target companies (file + --companies) so every path includes them.
    target_names = load_target_companies(config.TARGET_COMPANIES_PATH)
    if args.companies:
        target_names += [s.strip() for s in args.companies.split(",") if s.strip()]
    add_target_companies(result, target_names, aliases)

    if args.shortlist:
        print_shortlist(result, tier=args.tier, limit=args.limit)
        return 0

    if args.find_jobs:
        return run_find_jobs(result, aliases, args)

    if args.find_newgrad:
        return run_find_newgrad(result, aliases, args)

    if args.score:
        return run_score(result, aliases, args)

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
    print("the data. Next: --find-jobs (SerpApi) → --score (Gemini) → --report.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
