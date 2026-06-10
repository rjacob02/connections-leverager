"""Tests for ATS slug auto-discovery (offline — network layer is injected)."""
from discover import (ASHBY_URL, GREENHOUSE_URL, LEVER_URL, candidate_slugs,
                      probe_company)


def fake(mapping):
    """Build a get_json that returns canned responses keyed by exact URL."""
    return lambda url: mapping.get(url)


def test_candidate_slugs():
    # (slug, is_full): joined/hyphen are full-name; first-token is not.
    assert candidate_slugs("Purdue Pharma") == [
        ("purduepharma", True), ("purdue-pharma", True), ("purdue", False)]
    # "&"/"and" tokens dropped.
    assert candidate_slugs("Johnson & Johnson") == [
        ("johnsonjohnson", True), ("johnson-johnson", True), ("johnson", False)]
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


def test_first_token_false_positive_is_rejected():
    # The real bug we saw: a board literally named "charles" is NOT Charles
    # Schwab. "charles" is a first-token slug, so it needs a STRONG match.
    mapping = {GREENHOUSE_URL.format(slug="charles"): {"name": "charles"}}
    hit = probe_company("Charles Schwab", get_json=fake(mapping))
    assert hit is None


def test_first_token_lever_hit_is_skipped():
    # A Lever board at a first-token slug of a multi-word company is unverifiable
    # and must be skipped (no name to confirm against).
    mapping = {LEVER_URL.format(slug="foo"): [{"hostedUrl": "https://jobs.lever.co/foo/1"}]}
    assert probe_company("Foo Bar", get_json=fake(mapping)) is None


def test_lever_fallback_is_unverified():
    mapping = {LEVER_URL.format(slug="ramp"): [{"hostedUrl": "https://jobs.lever.co/ramp/abc"}]}
    hit = probe_company("Ramp", get_json=fake(mapping))
    assert hit is not None
    assert hit.ats == "lever" and hit.verified is False and hit.confidence >= 0.6


def test_no_board_anywhere_returns_none():
    hit = probe_company("Some Obscure LLC", get_json=fake({}))
    assert hit is None
