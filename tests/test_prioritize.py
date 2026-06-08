"""Tests for prioritization (step 6, brought forward)."""
from pathlib import Path

import ingest
from prioritize import niche_keywords_in, prioritize

FIXTURES = Path(__file__).parent / "fixtures"   # Alice.csv, Bob.csv


def test_niche_matches_whole_words_only():
    assert niche_keywords_in("Clinical Data Analyst") == ["clinical", "data"]
    assert niche_keywords_in("ML Engineer") == ["ml"]
    # Substrings must NOT match: "ai" in "maintain", "ml" in "html".
    assert niche_keywords_in("Maintenance of HTML templates") == []
    assert niche_keywords_in("") == []


def test_prioritize_ranks_by_contacts_then_flags_niche():
    result = ingest.ingest_folder(FIXTURES)
    ranked = prioritize(result)

    # Genentech has the most contacts (3) -> ranked first.
    assert ranked[0].display_name == "Genentech"
    assert ranked[0].contacts == 3

    # Flatiron Health is niche via its NAME ("health"); Google is not niche.
    by_name = {it.display_name: it for it in ranked}
    assert by_name["Flatiron Health"].is_niche
    assert "health" in by_name["Flatiron Health"].niche_hits
    assert not by_name["Google"].is_niche


def test_tier_filters_to_niche_only():
    result = ingest.ingest_folder(FIXTURES)
    tiered = {it.display_name for it in prioritize(result, tier=True)}
    # Niche (via title or name): Genentech, IQVIA, Flatiron Health.
    assert {"Genentech", "IQVIA", "Flatiron Health"} <= tiered
    # Non-niche excluded.
    assert "Google" not in tiered and "Veeva Systems, Inc." not in tiered
