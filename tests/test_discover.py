"""Tests for ATS slug auto-discovery (offline — network layer is injected)."""
from discover import (ASHBY_URL, GREENHOUSE_URL, LEVER_URL, candidate_slugs,
                      probe_company)


def fake(mapping):
    """Build a get_json that returns canned responses keyed by exact URL."""
    return lambda url: mapping.get(url)


def test_candidate_slugs():
    assert candidate_slugs("Purdue Pharma") == ["purduepharma", "purdue-pharma", "purdue"]
    # "&"/"and" tokens dropped.
    assert candidate_slugs("Johnson & Johnson") == ["johnsonjohnson", "johnson-johnson", "johnson"]
    assert candidate_slugs("") == []


def test_verified_greenhouse_hit_short_circuits():
    mapping = {GREENHOUSE_URL.format(slug="veeva"): {"name": "Veeva Systems"}}
    hit = probe_company("Veeva Systems", get_json=fake(mapping))
    assert hit is not None
    assert (hit.ats, hit.slug, hit.verified) == ("greenhouse", "veeva", True)


def test_greenhouse_board_for_different_company_is_rejected():
    # A board exists at this slug, but its name is clearly a different company.
    mapping = {GREENHOUSE_URL.format(slug="intuitive"): {"name": "Acme Widgets Co"}}
    hit = probe_company("Intuitive Surgical", get_json=fake(mapping))
    assert hit is None   # name mismatch -> not accepted, no other ATS present


def test_lever_fallback_is_unverified():
    mapping = {LEVER_URL.format(slug="ramp"): [{"hostedUrl": "https://jobs.lever.co/ramp/abc"}]}
    hit = probe_company("Ramp", get_json=fake(mapping))
    assert hit is not None
    assert hit.ats == "lever" and hit.verified is False and hit.confidence >= 0.6


def test_no_board_anywhere_returns_none():
    hit = probe_company("Some Obscure LLC", get_json=fake({}))
    assert hit is None
