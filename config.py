"""Central configuration: paths, rate limits, model IDs, and tunable constants.

Edit constants here rather than scattering literals through the codebase.
No secrets live in this file — those come from `.env` (see `.env.example`),
loaded via python-dotenv in `main.py`.
"""
from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
CSV_DIR = DATA_DIR / "csvs"            # drop one Connections.csv per friend here
DB_PATH = DATA_DIR / "job_search.db"
SERPAPI_CACHE_PATH = DATA_DIR / "serpapi_cache.json"   # discovered postings, pre-scoring
CONFIG_DIR = PROJECT_ROOT / "config"
ALIASES_PATH = CONFIG_DIR / "company_aliases.json"        # variant name -> canonical name
TARGET_COMPANIES_PATH = CONFIG_DIR / "target_companies.json"  # extra companies to search
REPORT_PATH = PROJECT_ROOT / "report.md"
PROFILE_PATH = PROJECT_ROOT / "profile.md"   # full résumé (gitignored); overrides CANDIDATE_PROFILE

# ---------------------------------------------------------------------------
# LLM — Google Gemini via Vertex AI, authenticated with ADC (not an API key).
# ---------------------------------------------------------------------------
# Vertex project/location come from `.env`. Usage is billed to GCP credits.
GCP_PROJECT = os.getenv("GCP_PROJECT")
GCP_LOCATION = os.getenv("GCP_LOCATION", "us-central1")

# Gemini 1.5 models are RETIRED — do not use them. Confirm current IDs in the
# Vertex docs if these ever stop resolving.
#
# Gemini 3 Flash (preview) is the scorer model: unlike 2.5 it allows the JSON
# response schema TOGETHER with the URL Context tool (so grounded scoring keeps
# strict structured output), and it reasons better about job leveling. It is
# served ONLY from the `global` endpoint — hence GEMINI_LOCATION below, which the
# scorer uses instead of GCP_LOCATION. If the preview ID stops resolving, fall
# back to "gemini-2.5-flash" (GA, us-central1) — but note 2.5 cannot combine the
# schema with a tool, so grounded mode there relies on lenient JSON parsing.
GEMINI_MODEL = "gemini-3-flash-preview"
GEMINI_LOCATION = os.getenv("GEMINI_LOCATION") or "global"

# Scoring backend: "gemini" (google-genai) or "claude" (Anthropic on Vertex AI
# Model Garden). Both authenticate with the SAME ADC — no API key. Claude uses
# the `anthropic` SDK's AnthropicVertex client; enable the model in Model Garden
# once. On Vertex, Claude has no URL Context / web-fetch tool, so grounded mode
# fetches the posting text locally (jobs already carrying a description skip it).
SCORER_PROVIDER = os.getenv("SCORER_PROVIDER", "gemini")   # "gemini" | "claude"
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5")
CLAUDE_LOCATION = os.getenv("CLAUDE_LOCATION") or "global"

# Minimum LLM match rating (1-10) to surface a job in the final report.
MIN_MATCH_RATING = 7

# "Companies" that aren't real employers — skipped during job discovery so they
# don't waste ATS probes / SerpApi searches / LLM calls. Matched on normalized
# name. Extend as needed.
NON_EMPLOYERS = {
    "none", "n/a", "na", "self-employed", "self employed", "freelance",
    "freelancer", "independent", "independent consultant", "retired",
    "unemployed", "student", "looking for opportunities", "open to work",
}

# ---------------------------------------------------------------------------
# Rate limits — throttle EVERY outbound call, not only on failures.
# (Enforcement is implemented in step 7's rate limiter; these are the knobs.)
# ---------------------------------------------------------------------------
# Gemini free tier is ~5-15 RPM depending on model; keep a conservative floor.
GEMINI_RPM = 10
GEMINI_MIN_INTERVAL_S = 60.0 / GEMINI_RPM

# SerpApi Starter plan: 1,000 searches/month, 200/hour throughput.
SERPAPI_PER_HOUR = 200
SERPAPI_PER_MONTH = 1000
SERPAPI_MIN_INTERVAL_S = 3600.0 / SERPAPI_PER_HOUR   # 18s between calls (<=200/hr)
# Safety cap on searches in a single run, so one batch can't drain the month.
# ~128 niche companies x 3 role families = ~384, so 400 lets a full run finish.
SERPAPI_MAX_PER_RUN = 400

# Google Jobs search parameters (US nationwide).
JOB_LOCATION = "United States"
SERPAPI_HL = "en"   # interface language
SERPAPI_GL = "us"   # country

# Free job source: SimplifyJobs/New-Grad-Positions machine-readable feed
# (the README table is generated from this file). Public; no key, no spend.
NEWGRAD_LISTINGS_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/"
    "dev/.github/scripts/listings.json"
)

# HTTP retry / backoff (for HTTP 429 and transient errors).
HTTP_MAX_RETRIES = 5
HTTP_BACKOFF_BASE_S = 2.0        # delay = HTTP_BACKOFF_BASE_S ** attempt
HTTP_TIMEOUT_S = 30

# ---------------------------------------------------------------------------
# Company-name normalization (used to build the matching key in ingest.py)
# ---------------------------------------------------------------------------
# Trailing legal suffixes stripped from the *matching key* only; the original
# display name is preserved. Tune as needed — "group"/"holdings" are borderline
# and may over-merge; remove them if that happens to you.
COMPANY_SUFFIXES = {
    "inc", "incorporated", "llc", "llp", "lp", "ltd", "limited",
    "corp", "corporation", "co", "company", "gmbh", "plc", "sa",
    "ag", "nv", "bv", "pllc", "pte", "pvt", "private", "group", "holdings",
}

# Fuzzy "possible duplicate companies" detector (shown in --dry-run only — it
# never merges automatically; it just suggests entries for company_aliases.json).
# Higher = stricter (fewer suggestions). 0.0-1.0.
DUP_SIMILARITY_THRESHOLD = 0.85

# ---------------------------------------------------------------------------
# Prioritization (step 6). Matched case-insensitively as whole words against
# company names + contact positions — NOT naive substring (so "ai" won't match
# "maintain"). The matcher is implemented in the prioritization step.
# ---------------------------------------------------------------------------
NICHE_KEYWORDS = [
    "pharma", "pharmaceutical", "health", "healthcare", "biotech",
    "biopharma", "clinical", "life science", "life sciences", "medical",
    "medtech", "genomics", "diagnostics", "ai", "ml", "machine learning",
    "artificial intelligence", "genai", "data science", "data",
]

# ---------------------------------------------------------------------------
# Cheap job pre-filter (step 4) — plausibly entry-level signals, applied
# BEFORE the LLM to save calls. Matched as whole words (logic lives in jobs.py).
# ---------------------------------------------------------------------------
ENTRY_LEVEL_INCLUDE = [
    "entry level", "entry-level", "new grad", "new-grad", "newgrad",
    "graduate", "associate", "junior", "early career", "early-career",
    "university", "campus", "rotational", "apprentice",
]
SENIOR_EXCLUDE = [
    "senior", "sr", "staff", "principal", "lead", "manager", "director",
    "vp", "vice president", "head of", "architect",
]
# In an ambiguous-title role, this many+ years of required experience marks it
# as not-entry-level (from the description), so we skip it before the LLM.
SENIOR_YEARS_MIN = 5

# Role-family queries for SerpApi Google Jobs. Each family = ONE search per
# company (q = "<company> <terms>"). Tune the terms to your targets; adding a
# family multiplies the per-run search spend.
ROLE_FAMILIES = [
    {"key": "eng",
     "terms": ("software engineer OR machine learning engineer OR AI engineer OR "
               "MLOps engineer OR backend engineer OR full stack developer")},
    {"key": "data_research",
     "terms": ("data scientist OR data analyst OR data engineer OR applied scientist "
               "OR research engineer OR bioinformatics")},
    {"key": "genai_consulting",
     "terms": ("generative AI OR LLM engineer OR AI product OR solutions engineer OR "
               "life sciences consultant OR technology consultant OR analytics consultant")},
]

# ---------------------------------------------------------------------------
# Candidate profile — embedded in the LLM system instruction (step 5).
# This is YOUR data (not third-party); edit freely.
# ---------------------------------------------------------------------------
CANDIDATE_PROFILE = """\
- Education: B.S. Computer Science & B.A. Mathematics, UNC Chapel Hill (Dec 2025).
- Specialization: AI/ML engineering, Generative AI frameworks, life sciences / HealthTech technology consulting.
- Experience: built enterprise AI agents on Google Vertex AI; architected secure GenAI
  POCs grounding Claude/Copilot LLMs on Veeva Vault docs under life-sciences compliance
  (21 CFR Part 11); built secure SQL Server / Azure data infrastructure; optimized
  Python/NoSQL backends; acted as offshore Scrum Lead.
- Skills: Python, PyTorch, Vertex AI, Azure, SQL Server, NoSQL, JavaScript/React/Node.js.
- Target roles: Machine Learning / AI Engineer (esp. HealthTech), Software Engineer,
  GenAI product roles, Life Sciences technology / analytics consultant — entry level.
"""


def load_candidate_profile() -> str:
    """Return the full résumé from profile.md if present, else CANDIDATE_PROFILE.

    profile.md is gitignored (it carries PII), so your résumé stays local while
    still driving the LLM's fit judgments. Read at scoring time, so edits to the
    file take effect without code changes.
    """
    try:
        if PROFILE_PATH.exists():
            import re
            raw = PROFILE_PATH.read_text(encoding="utf-8")
            # Strip HTML comments (the file's instructions) so only the résumé
            # reaches the model.
            text = re.sub(r"<!--.*?-->", "", raw, flags=re.DOTALL).strip()
            if text:
                return text
    except OSError:
        pass
    return CANDIDATE_PROFILE
