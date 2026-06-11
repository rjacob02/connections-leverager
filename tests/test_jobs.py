"""Tests for the SerpApi Google Jobs source (offline — network injected)."""
import pytest

import ingest
import jobs
from jobs import (JobPosting, SerpApiError, is_plausibly_entry_level,
                  same_employer, search_company)

# A trimmed SerpApi google_jobs response.
SAMPLE = {
    "jobs_results": [
        {
            "title": "Associate Machine Learning Engineer",
            "company_name": "Moderna",
            "location": "Cambridge, MA",
            "via": "via LinkedIn",
            "description": "Entry-level role on the ML platform team...",
            "detected_extensions": {"posted_at": "3 days ago", "schedule_type": "Full-time"},
            "apply_options": [{"title": "Apply on company site",
                               "link": "https://careers.moderna.com/jobs/123"}],
        },
        {
            "title": "Senior Staff Software Engineer",
            "company_name": "Moderna",
            "location": "Cambridge, MA",
            "description": "10+ years of experience required...",
            "apply_options": [{"title": "Apply", "link": "https://careers.moderna.com/jobs/999"}],
        },
    ]
}


def fake_get_json(response):
    return lambda url, params: response


def test_to_posting_uses_apply_link():
    postings = search_company("Moderna", api_key="x",
                              get_json=fake_get_json(SAMPLE),
                              role_families=[{"key": "eng", "terms": "engineer"}])
    assert all(isinstance(p, JobPosting) for p in postings)
    first = next(p for p in postings if p.title.startswith("Associate"))
    assert first.url == "https://careers.moderna.com/jobs/123"
    assert first.source == "serpapi"
    assert first.posted_at == "3 days ago"
    assert first.employer == "Moderna"      # actual employer captured


def test_same_employer_keeps_company_and_subsidiary_drops_others():
    # Exact and subsidiary (token containment) match.
    assert same_employer(ingest.normalize_company("SAP"), "SAP")
    assert same_employer(ingest.normalize_company("SAP"), "SAP America")
    # A staffing firm surfaced by an "SAP ..." query is NOT at SAP -> dropped.
    assert not same_employer(ingest.normalize_company("SAP"), "InfoVision Inc")
    # Empty employer -> keep (can't verify).
    assert same_employer(ingest.normalize_company("SAP"), "")
    # Trading-name suffix kept via prefix ("Moderna" vs "ModernaTX")...
    assert same_employer(ingest.normalize_company("Moderna"), "ModernaTX")
    # ...but the length guard stops short names over-matching ("SAP" vs "Sapient").
    assert not same_employer(ingest.normalize_company("SAP"), "Sapient")


def test_same_employer_is_alias_aware():
    amap = {"J.P. Morgan": "JPMorgan Chase & Co."}
    lookup = {ingest.normalize_company(k): v for k, v in amap.items()}
    lookup[ingest.normalize_company("JPMorgan Chase & Co.")] = "JPMorgan Chase & Co."
    expected = ingest.normalize_company("JPMorgan Chase & Co.")
    assert same_employer(expected, "J.P. Morgan", lookup)


def test_job_url_synthetic_fallback_is_deterministic():
    job = {"title": "Data Analyst", "location": "NYC"}   # no apply link / share link
    u1 = jobs._job_url("Acme", job)
    u2 = jobs._job_url("Acme", job)
    assert u1 == u2 and u1.startswith("gjob:")


def test_entry_level_filter():
    assert is_plausibly_entry_level("Associate Machine Learning Engineer")
    assert is_plausibly_entry_level("Software Engineer, New Grad")
    assert is_plausibly_entry_level("Software Engineer")               # ambiguous -> kept
    assert not is_plausibly_entry_level("Senior Software Engineer")
    assert not is_plausibly_entry_level("Sr AI/ Machine Learning Engineer")   # abbrev
    assert not is_plausibly_entry_level("Director of Data Science")
    # Ambiguous title but description demands many years -> dropped.
    assert not is_plausibly_entry_level("Software Engineer", "Requires 8+ years experience")


def test_search_company_dedupes_across_families():
    # Same response for every family -> the two jobs should appear once each.
    families = [{"key": "a", "terms": "x"}, {"key": "b", "terms": "y"}]
    postings = search_company("Moderna", api_key="x",
                              get_json=fake_get_json(SAMPLE), role_families=families)
    assert len({p.url for p in postings}) == len(postings) == 2


def test_http_get_json_retries_transient_timeout(monkeypatch):
    import requests
    calls = {"n": 0}

    class FakeResp:
        status_code = 200
        def json(self):
            return {"ok": True}

    def fake_get(url, params=None, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.exceptions.Timeout("read timed out")
        return FakeResp()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(jobs.time, "sleep", lambda *a, **k: None)
    assert jobs.http_get_json("https://serpapi.com/search.json", {}) == {"ok": True}
    assert calls["n"] == 3   # two timeouts retried, succeeded on the third


def test_serpapi_error_raised_on_error_field():
    bad = lambda url, params: {"error": "Invalid API key"}
    with pytest.raises(SerpApiError):
        search_company("Moderna", api_key="x", get_json=bad,
                       role_families=[{"key": "a", "terms": "x"}])


def test_no_results_error_is_treated_as_empty():
    empty = lambda url, params: {"error": "Google Jobs hasn't returned any results for this query."}
    postings = search_company("Obscure Co", api_key="x", get_json=empty,
                              role_families=[{"key": "a", "terms": "x"}])
    assert postings == []
