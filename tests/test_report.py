"""Tests for report generation (step 7) against an in-memory-ish DB."""
import db
import report as report_mod


def _seed(conn):
    cur = conn.cursor()
    cur.execute("INSERT INTO companies(normalized_name, display_name) VALUES('moderna','Moderna')")
    cid = cur.lastrowid
    # Jane reachable via two friends (intro paths merged in the report).
    for friend in ("Alice", "Bob"):
        cur.execute("INSERT INTO connections(company_id,name,position,mutual_friend) VALUES(?,?,?,?)",
                    (cid, "Jane Doe", "ML Engineer", friend))
    cur.execute("INSERT INTO connections(company_id,name,position,mutual_friend) VALUES(?,?,?,?)",
                (cid, "Sam Roe", "Data Scientist", "Alice"))
    conn.commit()
    return cid


def test_report_includes_qualifying_excludes_others(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    try:
        cid = _seed(conn)
        # Qualifying match.
        db.insert_job(conn, cid, job_title="Associate ML Engineer",
                      job_url="https://x/1", source="serpapi", match_rating=9,
                      is_good_match=True, is_entry_level=True,
                      rationale="Great overlap.", suggested_angle="Lead with Vertex.")
        # Below threshold -> excluded.
        db.insert_job(conn, cid, job_title="Data Analyst", job_url="https://x/2",
                      source="serpapi", match_rating=5, is_good_match=True,
                      is_entry_level=True, rationale="weak", suggested_angle="x")
        # Not entry-level -> excluded.
        db.insert_job(conn, cid, job_title="Senior MLE", job_url="https://x/3",
                      source="serpapi", match_rating=9, is_good_match=True,
                      is_entry_level=False, rationale="senior", suggested_angle="x")

        md, n = report_mod.build_report(conn)
        assert n == 1
        assert "Associate ML Engineer" in md
        assert "Data Analyst" not in md and "Senior MLE" not in md
        assert "Moderna | 9/10" in md
        # Intro paths merged per person.
        assert "Jane Doe — ML Engineer  (via Alice and Bob)" in md
        assert "Sam Roe" in md
    finally:
        conn.close()


def test_write_report_creates_file(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    try:
        cid = _seed(conn)
        db.insert_job(conn, cid, job_title="MLE I", job_url="https://x/9",
                      source="serpapi", match_rating=8, is_good_match=True,
                      is_entry_level=True, rationale="ok", suggested_angle="y")
        out = tmp_path / "report.md"
        path, n = report_mod.write_report(conn, out)
        assert path == out and n == 1
        assert "MLE I" in out.read_text()
    finally:
        conn.close()
