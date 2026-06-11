"""Tests for step 3: SQLite storage, idempotency, and re-normalization safety."""
from pathlib import Path

import db
import ingest
from ingest import normalize_company

FIXTURES = Path(__file__).parent / "fixtures"            # Alice.csv, Bob.csv
FIXTURES_NORM = Path(__file__).parent / "fixtures_norm"  # Carol.csv (Purdue/Initech)


def test_sync_creates_companies_and_connections(tmp_path):
    result = ingest.ingest_folder(FIXTURES)
    conn = db.connect(tmp_path / "t.db")
    try:
        stats = db.sync_companies_and_connections(conn, result)
        # 5 unique companies; 8 connection rows (one per intro path, incl. Jane x2).
        assert stats["companies"] == 5
        assert db.count_rows(conn, "companies") == 5
        assert stats["connections"] == 8
        assert db.count_rows(conn, "connections") == 8
    finally:
        conn.close()


def test_sync_is_idempotent(tmp_path):
    result = ingest.ingest_folder(FIXTURES)
    conn = db.connect(tmp_path / "t.db")
    try:
        db.sync_companies_and_connections(conn, result)
        db.sync_companies_and_connections(conn, result)   # run again
        assert db.count_rows(conn, "companies") == 5       # no duplicates
        assert db.count_rows(conn, "connections") == 8
    finally:
        conn.close()


def test_job_insert_is_idempotent_on_url(tmp_path):
    result = ingest.ingest_folder(FIXTURES)
    conn = db.connect(tmp_path / "t.db")
    try:
        db.sync_companies_and_connections(conn, result)
        cid = db.get_company_id(conn, normalize_company("Google"))
        url = "https://example.com/jobs/1"

        first = db.insert_job(conn, cid, job_title="SWE I", job_url=url,
                              source="greenhouse", match_rating=8)
        assert first is not None and db.job_exists(conn, url)

        # Second insert with the same URL is ignored (no re-scoring).
        again = db.insert_job(conn, cid, job_title="SWE I", job_url=url,
                              source="greenhouse", match_rating=1)
        assert again is None
        assert db.count_rows(conn, "jobs") == 1
        assert db.get_job(conn, url)["match_rating"] == 8   # original score intact
        assert url in db.get_existing_job_urls(conn)
    finally:
        conn.close()


def test_ensure_company_creates_then_returns_existing(tmp_path):
    """ensure_company makes a bare row for a connection-less employer, and that
    row survives a later sync because it has a job (pruning never drops it)."""
    result = ingest.ingest_folder(FIXTURES)
    conn = db.connect(tmp_path / "t.db")
    try:
        db.sync_companies_and_connections(conn, result)
        before = db.count_rows(conn, "companies")

        norm = normalize_company("Stripe")        # nobody connects here
        assert db.get_company_id(conn, norm) is None
        cid = db.ensure_company(conn, norm, "Stripe")
        assert cid is not None
        assert db.count_rows(conn, "companies") == before + 1
        # Idempotent: a second call returns the same id, no new row.
        assert db.ensure_company(conn, norm, "Stripe") == cid
        assert db.count_rows(conn, "companies") == before + 1

        # Attach a job, then re-sync: the connection-less company is preserved.
        db.insert_job(conn, cid, job_title="New Grad SWE",
                      job_url="https://stripe.com/jobs/1", source="newgrad", match_rating=8)
        db.sync_companies_and_connections(conn, result)
        assert db.get_company_id(conn, norm) == cid
    finally:
        conn.close()


def test_renormalization_merges_companies_but_preserves_job_scores(tmp_path):
    """The core guarantee: adding an alias and re-running merges company rows
    WITHOUT re-scoring or losing the paid-for job score."""
    job_url = "https://boards.example.com/purdue/scientist-1"

    # --- Run 1: no alias. Purdue and Purdue Pharmaceuticals are separate. ---
    conn = db.connect(tmp_path / "t.db")
    try:
        r1 = ingest.ingest_folder(FIXTURES_NORM)
        db.sync_companies_and_connections(conn, r1)
        pharma_id = db.get_company_id(conn, normalize_company("Purdue Pharmaceuticals"))
        assert pharma_id is not None

        # An expensive LLM-scored job lands under "Purdue Pharmaceuticals".
        db.insert_job(conn, pharma_id, job_title="Associate Scientist",
                      job_url=job_url, source="greenhouse", match_rating=9,
                      is_good_match=True, is_entry_level=True)
        assert db.count_rows(conn, "jobs") == 1

        # --- Run 2: user adds an alias merging both into "Purdue Pharma". ---
        alias_file = tmp_path / "company_aliases.json"
        alias_file.write_text(
            '{"Purdue": "Purdue Pharma", "Purdue Pharmaceuticals": "Purdue Pharma"}'
        )
        aliases = ingest.load_aliases(alias_file)
        r2 = ingest.ingest_folder(FIXTURES_NORM, aliases=aliases)
        stats = db.sync_companies_and_connections(conn, r2, aliases)

        # The two old companies are gone; one canonical company remains.
        assert db.get_company_id(conn, normalize_company("Purdue")) is None
        assert db.get_company_id(conn, normalize_company("Purdue Pharmaceuticals")) is None
        merged_id = db.get_company_id(conn, normalize_company("Purdue Pharma"))
        assert merged_id is not None

        # The job survived, unchanged, now pointing at the merged company.
        assert db.count_rows(conn, "jobs") == 1
        job = db.get_job(conn, job_url)
        assert job["match_rating"] == 9            # never re-scored
        assert job["company_id"] == merged_id      # re-pointed, not deleted
        assert stats["jobs_remapped"] == 1
    finally:
        conn.close()
