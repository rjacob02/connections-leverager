"""Tests for the Gemini scorer (offline — the model call is injected)."""
import json

import pytest

import scorer
from scorer import FitScore, ScorerError, score_job


def gen_returning(obj):
    """A fake generate() that returns the given object as JSON text."""
    return lambda prompt: json.dumps(obj)


def test_score_job_parses_and_normalizes():
    fs = score_job("Moderna", "Associate ML Engineer", "desc", "US",
                   gen_returning({
                       "is_entry_level": True, "is_good_fit": True,
                       "match_rating": 9, "rationale": "Strong ML overlap.",
                       "suggested_angle": "Lead with Vertex AI agent work."}))
    assert isinstance(fs, FitScore)
    assert fs.is_entry_level and fs.is_good_fit and fs.match_rating == 9
    assert fs.qualifies          # >= MIN_MATCH_RATING, entry-level, good fit


def test_rating_is_clamped_and_types_coerced():
    fs = score_job("X", "Y", "d", "US",
                   gen_returning({"is_entry_level": 1, "is_good_fit": 0,
                                  "match_rating": 99, "rationale": "", "suggested_angle": ""}))
    assert fs.match_rating == 10          # clamped to 1..10
    assert fs.is_entry_level is True and fs.is_good_fit is False
    assert not fs.qualifies               # good_fit False


def test_low_rating_does_not_qualify():
    fs = score_job("X", "Y", "d", "US",
                   gen_returning({"is_entry_level": True, "is_good_fit": True,
                                  "match_rating": 5, "rationale": "meh", "suggested_angle": "x"}))
    assert not fs.qualifies


def test_bad_json_raises():
    with pytest.raises(ScorerError):
        score_job("X", "Y", "d", "US", lambda prompt: "not json")


def test_build_user_prompt_truncates_description():
    long = "a" * 9000
    prompt = scorer.build_user_prompt("Co", "Title", long, "US")
    assert "Co" in prompt and "Title" in prompt
    # Description truncated to 6000 chars: a 6000-run is present, 6001 is not.
    assert ("a" * 6000) in prompt
    assert ("a" * 6001) not in prompt


def test_build_user_prompt_handles_missing_description():
    # New-grad-feed postings have no description; the prompt must say so and tell
    # the model not to penalize it (rather than sending a bare empty section).
    for empty in ("", "   ", None):
        prompt = scorer.build_user_prompt("Co", "Title", empty, "US")
        assert "Co" in prompt and "Title" in prompt
        assert "not provided" in prompt and "do NOT penalize" in prompt
