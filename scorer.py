"""Step 5: LLM fit-scoring with Gemini 3 Flash via Vertex AI.

Uses the google-genai SDK configured for Vertex (vertexai=True, project+location)
with Application Default Credentials — NO API key. Throttled per
config.GEMINI_MIN_INTERVAL_S; rate limits retry the same model with backoff.

Two scoring modes (the model call is injectable, so logic is testable offline):
  - Plain (default): native response schema forces clean JSON. Best when we
    already have a job description.
  - Grounded (--ground): also attaches the URL Context tool so Gemini fetches and
    reads the ACTUAL posting URL before judging — essential for the new-grad feed,
    whose entries are title-only. Gemini 3 allows the response schema together
    with the tool, so grounded output stays schema-clean. (On older models that
    reject the combo, _extract_json still parses prompt-requested JSON.)
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

import config


class ScorerError(Exception):
    """Raised when the model errors or returns unusable output."""


# Native Gemini response schema (a JSON-schema subset). NOT OpenAI-style.
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_entry_level": {"type": "boolean"},
        "is_good_fit": {"type": "boolean"},
        "match_rating": {"type": "integer"},
        "rationale": {"type": "string"},
        "suggested_angle": {"type": "string"},
    },
    "required": ["is_entry_level", "is_good_fit", "match_rating",
                 "rationale", "suggested_angle"],
}

def build_system_instruction(profile: str) -> str:
    return f"""\
You are a supportive early-career technical recruiter screening job postings for ONE
specific candidate. Judge fit on the role's actual work — responsibilities, required
skills, and years of experience — NOT the title wording. Titles vary: "Associate Data
Scientist", "Solutions Engineer I", "Member of Technical Staff" can all be great fits,
while "Software Engineer" can be senior in disguise.

Be GENEROUS, not conservative. The candidate is a strong, versatile new grad; when a
role is a plausible fit for their target areas (AI/ML, software, data, GenAI, life-
sciences/health tech, technology/analytics consulting), give them the benefit of the
doubt rather than nitpicking. Only rule a role OUT when it clearly requires a different
specialization (e.g. pure hardware/ASIC, mechanical, sales) or clear seniority.

MISSING DESCRIPTIONS: many postings arrive as title + company + location only, with no
description. That is NORMAL and is NOT a negative signal. When the description is absent,
infer the typical responsibilities for that title at that company from your own knowledge
and judge fit on that basis. NEVER lower the rating merely because the description is
missing — score it as you would a typical role with that title at that employer.

CANDIDATE PROFILE:
{profile}

Return JSON with exactly these fields:
- is_entry_level (bool): true if realistically open to a Dec-2025 new grad
  (0-3 years / associate / new-grad / entry / "I"/"1" level). Senior, staff, lead,
  manager, principal, or 5+ years required => false. Internships/co-ops for CURRENT
  students => false. When genuinely ambiguous, lean true.
- is_good_fit (bool): true if the role's work plausibly aligns with the candidate's
  skills or target roles. Lean true for AI/ML/software/data/GenAI/health-tech roles.
- match_rating (int 1-10): overall fit, 10 = ideal. A solid, plausible fit for the
  candidate's target roles merits 7-8; reserve 9-10 for excellent matches. Use 1-4
  only for roles that are clearly the wrong specialization or seniority.
- rationale (string, <= 2 sentences): concrete, role-specific reasoning.
- suggested_angle (string, 1 sentence): which part of the candidate's background to
  emphasize for THIS company/role when asking for a referral.
"""


@dataclass
class FitScore:
    is_entry_level: bool
    is_good_fit: bool
    match_rating: int
    rationale: str
    suggested_angle: str

    @property
    def qualifies(self) -> bool:
        return (self.is_entry_level and self.is_good_fit
                and self.match_rating >= config.MIN_MATCH_RATING)


def build_user_prompt(company: str, title: str, description: str, location: str = "",
                      url: Optional[str] = None) -> str:
    lines = [f"Company: {company}", f"Title: {title}", f"Location: {location}"]
    desc = (description or "").strip()
    if url:
        # Grounded mode: tell the model to read the real posting.
        lines += [
            f"Posting URL: {url}", "",
            "READ the posting at the URL above and judge fit from its ACTUAL content "
            "(responsibilities, required experience, seniority). If the page cannot be "
            "retrieved, judge from the title, company, and your own knowledge — do not "
            "penalize for that.",
            "",
            "Respond with ONLY a JSON object with exactly these fields: is_entry_level "
            "(bool), is_good_fit (bool), match_rating (int 1-10), rationale (string), "
            "suggested_angle (string). No markdown, no prose.",
        ]
        if desc:
            lines += ["", f"(Aggregator snippet, may be partial:)\n{desc[:2000]}"]
    elif desc:
        lines += ["", f"Job description:\n{desc[:6000]}"]
    else:
        lines += ["", "Job description: (not provided — infer the typical "
                  "responsibilities for this title at this company and judge fit on "
                  "that; do NOT penalize the rating for the missing description)."]
    return "\n".join(lines)


def _normalize(data: dict) -> FitScore:
    try:
        rating = int(data.get("match_rating"))
    except (TypeError, ValueError):
        rating = 1
    rating = max(1, min(10, rating))
    return FitScore(
        is_entry_level=bool(data.get("is_entry_level")),
        is_good_fit=bool(data.get("is_good_fit")),
        match_rating=rating,
        rationale=str(data.get("rationale", "")).strip(),
        suggested_angle=str(data.get("suggested_angle", "")).strip(),
    )


def _extract_json(raw: str) -> dict:
    """Parse a JSON object from a model reply, tolerating markdown fences/prose.

    Schema-enforced replies are already clean JSON; this also salvages replies
    from models/configs that can't enforce a schema (fenced or prose-wrapped JSON).
    """
    if not raw or not raw.strip():
        raise ScorerError("model returned an empty response")
    s = raw.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.DOTALL)   # strip code fences
    if m:
        s = m.group(1).strip()
    try:
        data = json.loads(s)
    except (TypeError, ValueError):
        i, j = s.find("{"), s.rfind("}")                      # last resort: {...}
        if 0 <= i < j:
            try:
                data = json.loads(s[i:j + 1])
            except (TypeError, ValueError) as e:
                raise ScorerError(f"model returned non-JSON: {e}") from e
        else:
            raise ScorerError("model returned non-JSON (no object found)")
    if not isinstance(data, dict):
        raise ScorerError("model JSON was not an object")
    return data


def score_job(company: str, title: str, description: str, location: str,
              generate: Callable[[str], str], url: Optional[str] = None) -> FitScore:
    """Score one posting. `generate(user_prompt) -> JSON string` (injectable).

    Pass `url` to enable grounded prompting (the generate() must have the URL
    Context tool attached; see build_generate(grounded=True)).
    """
    raw = generate(build_user_prompt(company, title, description, location, url))
    return _normalize(_extract_json(raw))


def _is_rate_limit(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    if code in (429, 503):
        return True
    text = str(exc).lower()
    return "resource_exhausted" in text or "rate limit" in text or "429" in text


def build_generate(project: Optional[str] = None, location: Optional[str] = None,
                   model: Optional[str] = None, grounded: bool = False
                   ) -> Callable[[str], str]:
    """Build the real Vertex-backed generate(). Requires ADC + a GCP project.

    grounded=True attaches the URL Context tool so the model fetches the posting
    URL in the prompt and judges from its real content. Gemini 3 allows the JSON
    response schema alongside the tool, so grounded mode keeps strict structured
    output (older models reject the combo — _extract_json still parses either way).

    The default model (Gemini 3 Flash preview) is served only from the `global`
    endpoint, so location defaults to config.GEMINI_LOCATION, NOT GCP_LOCATION.

    Imports google-genai lazily so the rest of the tool runs without it.
    """
    from google import genai
    from google.genai import types

    # Read env at call time: config captured these at import, possibly before
    # .env was loaded.
    project = project or os.getenv("GCP_PROJECT") or config.GCP_PROJECT
    location = location or os.getenv("GEMINI_LOCATION") or config.GEMINI_LOCATION
    if not project:
        raise ScorerError("GCP_PROJECT is not set (see .env / gcloud setup).")

    client = genai.Client(vertexai=True, project=project, location=location)
    model = model or config.GEMINI_MODEL
    si = build_system_instruction(config.load_candidate_profile())
    cfg_kwargs = dict(system_instruction=si, response_mime_type="application/json",
                      response_schema=RESPONSE_SCHEMA, temperature=0.1)
    if grounded:
        cfg_kwargs["tools"] = [types.Tool(url_context=types.UrlContext())]
    cfg = types.GenerateContentConfig(**cfg_kwargs)
    state = {"last": 0.0}

    def generate(user_prompt: str) -> str:
        last_err: Optional[Exception] = None
        # Retry the SAME model on rate limits (preview quota) with backoff —
        # there's no lighter model that also supports schema+tool.
        for attempt in range(config.HTTP_MAX_RETRIES):
            wait = config.GEMINI_MIN_INTERVAL_S - (time.monotonic() - state["last"])
            if wait > 0:
                time.sleep(wait)
            state["last"] = time.monotonic()
            try:
                resp = client.models.generate_content(
                    model=model, contents=user_prompt, config=cfg)
                return resp.text
            except Exception as e:  # noqa: BLE001 - normalize SDK errors
                last_err = e
                if _is_rate_limit(e):
                    time.sleep(config.HTTP_BACKOFF_BASE_S ** attempt)
                    continue
                raise ScorerError(str(e)) from e
        raise ScorerError(f"rate limited after {config.HTTP_MAX_RETRIES} retries: {last_err}")

    return generate
