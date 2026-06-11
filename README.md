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

## Privacy & hard constraints

- **No LinkedIn scraping.** The only LinkedIn data is the CSV files your friends
  voluntarily exported.
- **No paid people/company-enrichment APIs** (no Proxycurl/NinjaPear/etc.).
- **LLM is Google Gemini via Vertex AI** (ADC auth), not the OpenAI SDK.
- **All data stays local.** Friends' connection lists are third-party personal
  data: they are gitignored and never sent anywhere except the job lookups
  strictly required (a company name to a job board). The SQLite DB and the
  generated `report.md` are gitignored too.

## Build status

| Step | What | State |
|------|------|-------|
| 1 | Project scaffold + git + venv + requirements | ✅ done |
| 2 | CSV ingestion + company grouping (`--dry-run`) | ✅ done |
| 3 | SQLite storage (`db.py`) | ✅ done |
| 6a | Prioritization / tiering (`prioritize.py`, `--shortlist`) | ✅ done |
| 4a | ATS slug auto-discovery (`discover.py`, `--discover-ats`) | ✅ done |
| 6b | SerpApi Google Jobs source (`jobs.py`, `--find-jobs`) | ✅ done |
| 4 | ATS job fetchers — Greenhouse/Lever/Ashby | ⏸ deprioritized (≈no coverage for this list) |
| 5 | Vertex/Gemini fit scoring (`scorer.py`, `--score`) | ✅ done |
| 7 | Report of matches (`report.py`, `--report`) | ✅ done |

Until steps 3–7 land, only `--dry-run` does real work — and it makes **no
external calls and spends no money**.

## Setup

Requires **Python 3.11+**.

```bash
# 1. Create and populate a virtual environment
python3.11 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements.txt

# 2. Configure secrets (no secrets are committed)
cp .env.example .env
#   then edit .env: set GCP_PROJECT, GCP_LOCATION, and optionally SERPAPI_KEY
```

### Drop in your friends' CSVs

Put one LinkedIn `Connections.csv` export per friend in **`data/csvs/`**, named
after the friend — e.g. `Alice.csv`, `Bob Smith.csv`. The filename (minus
`.csv`) becomes the "mutual friend" who can introduce you. This folder's
contents are gitignored.

> How a friend exports: LinkedIn → **Settings & Privacy → Data Privacy → Get a
> copy of your data → Connections** → download the CSV.

### Authenticate Vertex AI (needed only for step 5+)

The LLM runs on Vertex AI using **Application Default Credentials** (not an API
key). You need the Google Cloud SDK:

```bash
# Install the gcloud CLI first (https://cloud.google.com/sdk/docs/install),
# then:
gcloud auth application-default login
gcloud config set project YOUR_GCP_PROJECT
```

Set `GCP_PROJECT` / `GCP_LOCATION` in `.env` to match. Gemini 1.5 models are
retired; this tool uses `gemini-2.5-flash` (falling back to
`gemini-2.5-flash-lite` under rate limits).

> ⚠️ `gcloud` is **not currently installed** on this machine — install it before
> running the scorer step.

### Fill in the ATS slug map (for free job sources)

Company name → ATS slug isn't automatic. Edit **`config/company_ats_map.json`**
for your priority companies. `ats` is one of `greenhouse` | `lever` | `ashby`;
`slug` is the company's job-board slug in that ATS:

```json
{
  "Veeva Systems": { "ats": "greenhouse", "slug": "veeva" }
}
```

Find the slug from a company's public job board URL, e.g.
`boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`,
`jobs.ashbyhq.com/<slug>`. Companies not in the map fall through to the optional
SerpApi source.

### Company-name normalization (handling variants)

Friends often spell the same employer differently. The tool merges variants in
three layers, cheapest first:

1. **Deterministic (automatic, free).** Case/whitespace, trailing legal suffixes
   (`Inc.`, `LLC`, ...), trailing parentheticals (`Acme (EMEA)` → `Acme`), and
   branch/region qualifiers after a separator (`X - North American Branch` → `X`).
   When variants merge, the **shortest** spelling becomes the display label.
2. **Manual alias map (you control).** For cases world-knowledge is needed
   (`Purdue` vs `Purdue Pharmaceuticals`), edit **`config/company_aliases.json`**,
   mapping each variant to one canonical name:
   ```json
   {
     "Purdue": "Purdue Pharma",
     "Purdue Pharmaceuticals": "Purdue Pharma"
   }
   ```
   An alias's canonical name always wins as the display label.
3. **Duplicate detector (suggestion only).** Every `--dry-run` prints a
   "POSSIBLE DUPLICATE COMPANIES" section — fuzzy/prefix matches it *thinks* are
   the same employer — plus a ready-to-paste starter snippet for the alias map.
   It never merges anything on its own; you decide.

> An optional LLM-assisted `--suggest-aliases` pass (proposes alias entries for
> your approval, sending only the bare list of company names) arrives with the
> Vertex/Gemini step. It will never auto-merge either.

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

## Usage

```bash
# Step 2 — verify ingestion & grouping on your real data (no external calls):
venv/bin/python main.py --dry-run

# Show only the top-N highest-value companies (by contact count):
venv/bin/python main.py --dry-run --limit 20

# Step 3 — persist companies + connections to SQLite (still local, no cost):
venv/bin/python main.py

# Prioritized shortlist — rank companies by contacts + niche fit (no cost):
venv/bin/python main.py --shortlist             # top companies overall
venv/bin/python main.py --shortlist --tier      # niche only (pharma/health/AI-ML)
venv/bin/python main.py --shortlist --limit 0   # all of them

# Auto-discover free ATS slugs for your top companies (free public APIs, no key;
# MAKES NETWORK CALLS). Proposes entries to paste into company_ats_map.json:
venv/bin/python main.py --discover-ats --tier --limit 50

# Find jobs via SerpApi Google Jobs (SPENDS SerpApi searches; needs SERPAPI_KEY
# in .env). Caches entry-level candidates to data/serpapi_cache.json for scoring:
venv/bin/python main.py --find-jobs --tier --limit 3    # quick smoke test (~9 searches)
venv/bin/python main.py --find-jobs --tier              # full niche run (~384 searches)

# Score cached candidates with Gemini (Vertex AI; needs gcloud ADC + GCP_PROJECT).
# Idempotent: only net-new job URLs are scored, so re-runs are cheap.
venv/bin/python main.py --score

# Write report.md of qualifying matches (local, no cost):
venv/bin/python main.py --report
```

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
--discover-ats    probe free ATS APIs for slugs (network, no key)
--find-jobs       search SerpApi, cache candidates (spends searches; resumable)
--score           score cached candidates with Gemini (needs gcloud/GCP_PROJECT)
--report          write report.md of qualifying matches (DB only, no cost)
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
ingest.py                  CSV parsing, company normalization, grouping  [step 2]
main.py                    CLI orchestrator
config/company_ats_map.json  company → ATS slug map (you fill this in)
data/csvs/                 your friends' Connections.csv exports (gitignored)
data/job_search.db         SQLite store (gitignored)            [step 3]
tests/                     fixtures + tests
```
