# Connections Leverager

A **personal, local-only** tool for running a referral-driven job search.

A few friends each export their own LinkedIn connections (the native,
LinkedIn-sanctioned `Connections.csv` export — **not scraped**). Those people
are your potential second-degree intro targets. For every company that appears
across your friends' lists, this tool finds current open entry-level / new-grad
roles, scores the fit against your background with an LLM, and shows you **every**
connection you have inside that company and which friend can introduce you — so
you can pick the best person to ask.

```
ingest CSVs → group by company → find open jobs → LLM-score new jobs → store → re-runs only process net-new jobs
```

## Highlights

- **End-to-end, CLI-orchestrated pipeline:** CSV ingest → company-name
  normalization → prioritization → multi-source job discovery → LLM fit-scoring →
  reporting → a live Google Sheets tracker.
- **Idempotent & resumable by design:** expensive LLM scores are keyed by job URL
  and never re-paid; a ~1,200-role scoring run survived repeated interruptions and
  resumed with zero wasted work.
- **Grounded LLM scoring:** Gemini 3 on Vertex AI uses the URL Context tool to
  read each *actual* job posting before rating fit against a résumé — which
  measurably improved calibration over title-only scoring.
- **Merge-safe Google Sheets sync:** per-helper tabs, an overlap indicator, and a
  live cross-tab status formula — refreshes data without ever clobbering human
  edits. Auth via service-account impersonation (no key file).
- **Privacy-first:** third-party connection data never leaves the machine; only a
  company name + role keywords are ever sent to a job board.

**Stack:** Python 3.11 · SQLite · pandas · Google Gemini 3 on Vertex AI
(`google-genai`, ADC) · SerpApi Google Jobs · Google Sheets API · pytest.

## Privacy & design constraints

- **No LinkedIn scraping.** The only LinkedIn data is the CSV files your friends
  voluntarily exported.
- **No paid people/company-enrichment APIs** (no Proxycurl/NinjaPear/etc.).
- **LLM is Google Gemini via Vertex AI** (ADC auth), not the OpenAI SDK.
- **All data stays local.** Friends' connection lists are third-party personal
  data: they are gitignored and never sent anywhere except the job lookups
  strictly required (a company name to a job board). The SQLite DB and the
  generated `report.md` are gitignored too.

## Pipeline

| Stage | Module | Command |
|------|------|-------|
| Ingest CSVs + group by company | `ingest.py` | `--dry-run` |
| Store companies/connections (SQLite, idempotent) | `db.py` | (default run) |
| Prioritize by contacts + niche fit | `prioritize.py` | `--shortlist` |
| Find open jobs (SerpApi Google Jobs, resumable) | `jobs.py` | `--find-jobs` |
| Find new-grad roles (free GitHub feed) | `newgrad.py` | `--find-newgrad` |
| LLM fit-scoring (Gemini 3 or Claude on Vertex AI) | `scorer.py` | `--score` |
| Report + CSV / Google Sheets tracker | `report.py`, `gsheets.py` | `--report [--sheets]` |

`--dry-run`, `--shortlist`, and `--find-newgrad` make **no paid external calls
and spend no money** (`--find-newgrad` only downloads a public file);
`--find-jobs` spends SerpApi searches; `--score` spends Gemini (Vertex) tokens.

## Setup

Requires **Python 3.11+**.

```bash
# 1. Create and populate a virtual environment
python3.11 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements.txt

# 2. Configure secrets (no secrets are committed)
cp .env.example .env
#   then edit .env: set GCP_PROJECT, and optionally SERPAPI_KEY / Sheets settings
```

### Drop in your friends' CSVs

Put one LinkedIn `Connections.csv` export per friend in **`data/csvs/`**, named
after the friend — e.g. `Alice.csv`, `Bob Smith.csv`. The filename (minus
`.csv`) becomes the "mutual friend" who can introduce you. This folder's
contents are gitignored.

> How a friend exports: LinkedIn → **Settings & Privacy → Data Privacy → Get a
> copy of your data → Connections** → download the CSV.

### Authenticate Vertex AI (needed for scoring)

The LLM runs on Vertex AI using **Application Default Credentials** (not an API
key). Install the [gcloud CLI](https://cloud.google.com/sdk/docs/install), then:

```bash
gcloud auth application-default login
gcloud config set project YOUR_GCP_PROJECT
```

Set `GCP_PROJECT` in `.env` to match. The scorer is a **pluggable Vertex AI
backend** (`SCORER_PROVIDER`), and both options use the same ADC — no API key:

- **`gemini`** (default) — **Gemini 3 Flash** (`gemini-3-flash-preview`) via
  `google-genai`, served from the `global` endpoint. To fall back to a GA model,
  set `GEMINI_MODEL=gemini-2.5-flash` and `GEMINI_LOCATION=us-central1`.
- **`claude`** — **Claude on Vertex AI Model Garden** (default `claude-sonnet-5`)
  via the Anthropic SDK's `AnthropicVertex` client. Enable the model in Model
  Garden once. Claude has no URL Context tool on Vertex, so `--ground` fetches
  each posting's text locally instead (jobs that already have a description skip
  the fetch); JSON is still schema-shaped and parsed leniently.

Rate limits retry with backoff either way.

### Company-name normalization (handling variants)

Friends often spell the same employer differently. The tool merges variants in
three layers, cheapest first:

1. **Deterministic (automatic, free).** Case/whitespace, trailing legal suffixes
   (`Inc.`, `LLC`, ...), trailing parentheticals (`Acme (EMEA)` → `Acme`), and
   branch/region qualifiers after a separator (`X - North American Branch` → `X`).
   When variants merge, the **shortest** spelling becomes the display label.
2. **Manual alias map (you control).** For cases needing world-knowledge
   (`Purdue` vs `Purdue Pharmaceuticals`), copy the example and edit it:
   ```bash
   cp config/company_aliases.example.json config/company_aliases.json
   ```
   Map each variant to one canonical name (`{"Purdue": "Purdue Pharma"}`); the
   canonical name always wins as the display label. Your real map is gitignored.
3. **Duplicate detector (suggestion only).** Every `--dry-run` prints a
   "POSSIBLE DUPLICATE COMPANIES" section — fuzzy/prefix matches it *thinks* are
   the same employer — plus a ready-to-paste starter snippet for the alias map.
   It never merges anything on its own; you decide.

### Personalize: profile & target companies

- **`profile.md`** (gitignored) — your full résumé, fed verbatim into the LLM's
  scoring prompt. Richer detail → better fit ratings. Falls back to
  `config.CANDIDATE_PROFILE` if the file is empty/missing.
- **`config/target_companies.json`** — a JSON list of companies to search even
  if no friend connects you there, e.g. `["Anthropic", "Hugging Face"]`. They're
  scored like the rest and appear in the report flagged "no connection yet". You
  can also pass `--companies "Anthropic, OpenAI"` ad hoc.
- **Role-family queries** live in `config.ROLE_FAMILIES` (each = one SerpApi
  search per company). Broaden/narrow the terms to taste.
- By default the LLM judges entry-level fit on every at-company posting; pass
  `--prefilter` to also drop obviously-senior titles before the LLM.
- **`--ground`** (with `--score`) attaches Vertex AI's **URL Context** tool, so
  Gemini fetches and reads each posting's real page before rating — essential for
  the new-grad feed, whose entries are title-only. It works on any host (Workday,
  Greenhouse, company sites) and stays on Vertex + ADC (no API key). Gemini 3
  keeps the strict JSON response-schema alongside the tool; the trade-off is just
  more tokens and latency (it reads each page). Without `--ground`, title-only
  roles are judged from title + company + the model's own knowledge
  (faster/cheaper, less accurate).

## Usage

```bash
# Verify ingestion & grouping on your real data (no external calls):
venv/bin/python main.py --dry-run

# Show only the top-N highest-value companies (by contact count):
venv/bin/python main.py --dry-run --limit 20

# Persist companies + connections to SQLite (still local, no cost):
venv/bin/python main.py

# Prioritized shortlist — rank companies by contacts + niche fit (no cost):
venv/bin/python main.py --shortlist             # top companies overall
venv/bin/python main.py --shortlist --tier      # niche only (pharma/health/AI-ML)
venv/bin/python main.py --shortlist --limit 0   # all of them

# Find jobs via SerpApi Google Jobs (SPENDS SerpApi searches; needs SERPAPI_KEY
# in .env). Caches entry-level candidates to data/serpapi_cache.json for scoring:
venv/bin/python main.py --find-jobs --tier --limit 3    # quick smoke test (~9 searches)
venv/bin/python main.py --find-jobs --tier              # full niche run (~384 searches)

# Find new-grad roles from the free SimplifyJobs/New-Grad-Positions GitHub feed.
# No API key, no SerpApi spend — just downloads a public file and caches active
# US roles (companies you connect to are ordered first, so --limit keeps those):
venv/bin/python main.py --find-newgrad --limit 50       # top 50 (network roles first)
venv/bin/python main.py --find-newgrad                  # all active US roles (~1,800)

# Score cached candidates with Gemini (Vertex AI; needs gcloud ADC + GCP_PROJECT).
# Idempotent: only net-new job URLs are scored, so re-runs are cheap.
venv/bin/python main.py --score
venv/bin/python main.py --score --network-only   # only companies you connect to
venv/bin/python main.py --score --ground          # READ each posting URL (see below)

# Write report.md of qualifying matches (local, no cost):
venv/bin/python main.py --report

# Export the matches to a CSV application tracker (local, no cost):
venv/bin/python export_csv.py                 # -> report.csv

# Sync the matches into a Google Sheet (merge-safe; keeps your Status/Notes):
venv/bin/python main.py --report --sheets     # or: venv/bin/python gsheets.py
```

### Track applications in a CSV or Google Sheet

- **`export_csv.py`** writes `report.csv` — the same warm-first, deduped matches
  plus blank **Status / Applied Date / Notes** columns. Open in Excel/Sheets.
- **`gsheets.py`** (or `--report --sheets`) pushes the matches into a Google
  Sheet via the Sheets API, across several tabs (it only touches the ones it
  owns — any "Manual" tab you keep is left alone):
  - **Matches** — every qualifying role; your Status / Applied Date / Notes are
    preserved (matched on Company + Role).
  - **one tab per helper** (named by the mutual friend) — the companies *they*
    can introduce you to, one row each, with their contacts, a **My Status**
    column (a live formula that mirrors your Matches statuses for that company,
    combining distinct ones — read-only, updates instantly), an **Overlap With**
    column (naming any other helper who also knows that company; those rows are
    highlighted), a **Can Intro?** checkbox, and a **Note**. Checkbox + note are
    theirs and are preserved on re-sync.
  - **Cold** — companies with no connection; Status / Note preserved.

  It's **merge-safe**: re-running refreshes the data but never wipes anyone's edits.
  Auth uses **service-account impersonation** (no key file): Google blocks the
  default gcloud client from Workspace scopes, and many orgs block SA keys, so
  your existing user ADC mints a short-lived Sheets token for a service account.
  Vertex auth is untouched. One-time setup:
  1. GCP console → **IAM & Admin → Service Accounts** → create one (no roles needed).
  2. Grant **your** user **Service Account Token Creator**
     (`roles/iam.serviceAccountTokenCreator`) **on that SA**, and enable the
     **IAM Service Account Credentials API**.
  3. Create a Google Sheet, **Share it (Editor)** with the SA's email.
  4. In `.env`: set `GSHEET_SA_IMPERSONATE` to the SA email and `GSHEET_ID` to the
     sheet id. (If your org *does* allow SA keys, you can instead set
     `GSHEET_SA_KEY` to a downloaded JSON key.)

SerpApi spend: ~3 role-family searches per company. A full niche run (~128
companies) ≈ 384 searches, so ~2 runs/month on the 1,000/month Starter plan.
Searches are spent every run (idempotency saves only the LLM scoring step).

Re-running after editing `company_aliases.json` is safe and idempotent: companies
and connections are rebuilt, and any future job scores (keyed by URL) are
preserved — merged companies have their jobs re-pointed, never re-scored.

Full CLI:

```
--dry-run         ingest + print company→contacts map (no DB write, no cost)
--shortlist       rank companies by contacts + niche fit
--find-jobs       search SerpApi, cache candidates (spends searches; resumable)
--find-newgrad    pull active US new-grad roles from the free GitHub feed (no cost)
--score           score cached candidates with Gemini (needs gcloud/GCP_PROJECT)
--network-only    with --score: only score companies where you have a connection
--ground          with --score: read each posting URL via Vertex URL Context tool
--report          write report.md of qualifying matches (DB only, no cost)
--sheets          with --report: also sync matches to a Google Sheet (merge-safe)
--tier            restrict to niche-matching companies (+ target companies)
--limit N         top-N companies (0 = all)
--companies "A,B" extra target companies to search regardless of connections
--prefilter       drop obvious senior titles before the LLM (default: LLM judges)
--fresh           restart --find-jobs, ignoring the resumable cache
--csv-dir DIR     folder of friends' CSVs (default: data/csvs)
--db PATH         SQLite database file (default: data/job_search.db)
```

## Tests

```bash
venv/bin/pytest -q
```

Tests run against synthetic fixtures in `tests/fixtures/` (no real personal data).

## Project layout

```
config.py                  paths, rate limits, model IDs, candidate profile
ingest.py                  CSV parsing, company normalization, grouping
prioritize.py              rank companies by contacts + niche fit
jobs.py                    SerpApi Google Jobs source
newgrad.py                 SimplifyJobs/New-Grad-Positions feed (free source)
scorer.py                  Gemini (Vertex AI) fit-scoring
report.py                  report.md of qualifying matches
export_csv.py              report.csv application tracker (warm-first, deduped)
gsheets.py                 merge-safe sync of matches to a Google Sheet (ADC)
main.py                    CLI orchestrator
profile.md                 your résumé (gitignored) — drives scoring
config/company_aliases.example.json  sample variant → canonical map (copy to
                             company_aliases.json, which is gitignored)
config/target_companies.json extra companies to search (no connection needed)
data/csvs/                 your friends' Connections.csv exports (gitignored)
data/job_search.db         SQLite store (gitignored)
tests/                     fixtures + tests
```
