"""Tests for user target companies (search regardless of connections)."""
from pathlib import Path

import db
import ingest
import report as report_mod
from ingest import add_target_companies, load_target_companies, normalize_company

FIXTURES = Path(__file__).parent / "fixtures"


def test_load_target_companies(tmp_path):
    p = tmp_path / "target_companies.json"
    p.write_text('["Anthropic", "  Hugging Face  ", ""]')
    assert load_target_companies(p) == ["Anthropic", "Hugging Face"]
    assert load_target_companies(tmp_path / "missing.json") == []


def test_add_target_companies_injects_and_marks(tmp_path):
    result = ingest.ingest_folder(FIXTURES)
    before = len(result.companies)
    add_target_companies(result, ["Anthropic"], aliases={})
    key = normalize_company("Anthropic")
    assert key in result.targets
    assert key in result.companies
    assert len(result.companies[key].contacts) == 0     # no connection there
    assert len(result.companies) == before + 1


def test_target_already_connected_keeps_contacts():
    result = ingest.ingest_folder(FIXTURES)
    # Google IS in the fixtures (Sara Kim). Targeting it shouldn't wipe contacts.
    add_target_companies(result, ["Google"], aliases={})
    g = result.companies[normalize_company("Google")]
    assert len(g.contacts) == 1
    assert normalize_company("Google") in result.targets


def test_report_notes_target_with_no_connection(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    try:
        conn.execute("INSERT INTO companies(normalized_name, display_name) VALUES('anthropic','Anthropic')")
        cid = conn.execute("SELECT company_id FROM companies").fetchone()["company_id"]
        db.insert_job(conn, cid, job_title="Member of Technical Staff", job_url="https://x/1",
                      source="serpapi", match_rating=9, is_good_match=True,
                      is_entry_level=True, rationale="great", suggested_angle="lead with GenAI")
        md, n = report_mod.build_report(conn)
        assert n == 1 and "Anthropic | 9/10" in md
        assert "no connection yet" in md
    finally:
        conn.close()
