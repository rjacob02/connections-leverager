"""Tests for step 2: CSV ingestion + normalization + grouping.

Run with:  venv/bin/pytest -q
Uses the synthetic fixtures in tests/fixtures/ (no real personal data).
"""
from pathlib import Path

import ingest
from ingest import normalize_company

FIXTURES = Path(__file__).parent / "fixtures"


def test_normalize_strips_suffixes_and_case():
    # Suffix + punctuation variants collapse to the same key.
    assert normalize_company("Veeva Systems, Inc.") == normalize_company("Veeva Systems")
    assert normalize_company("Genentech") == normalize_company("Genentech, Inc.")
    # Case and whitespace are normalized.
    assert normalize_company("  ACME   corp ") == "acme"
    # Empty / whitespace-only -> None.
    assert normalize_company("") is None
    assert normalize_company("   ") is None
    assert normalize_company(None) is None
    # A name that is *only* a suffix must not vanish.
    assert normalize_company("LLC") == "llc"


def test_header_detection_ignores_variable_preamble():
    # Alice's header is on line index 3, Bob's on index 4 — neither is hardcoded.
    alice_lines = (FIXTURES / "Alice.csv").read_text().splitlines(keepends=True)
    bob_lines = (FIXTURES / "Bob.csv").read_text().splitlines(keepends=True)
    assert ingest._locate_header(alice_lines) == 3
    assert ingest._locate_header(bob_lines) == 4


def test_ingest_folder_groups_and_keeps_intro_paths():
    result = ingest.ingest_folder(FIXTURES)

    assert set(result.files_ok) == {"Alice.csv", "Bob.csv"}
    assert set(result.friends) == {"Alice", "Bob"}

    # Row with no company (Mark Lee) is dropped.
    assert result.rows_dropped_no_company == 1

    # Genentech merges "Genentech", "Genentech, Inc." across both friends.
    # Three DISTINCT people (Raj, Tom, Carlos) -> 3 contacts.
    gen = result.companies[normalize_company("Genentech")]
    assert len(gen.contacts) == 3
    assert {f for c in gen.contacts for f in c.mutual_friends} == {"Alice", "Bob"}

    # Jane Doe reached via BOTH friends at Veeva is ONE contact with two paths,
    # not two contacts (no double-counting).
    veeva = result.companies[normalize_company("Veeva Systems")]
    assert len(veeva.contacts) == 1
    jane = veeva.contacts[0]
    assert jane.name == "Jane Doe"
    assert jane.mutual_friends == ["Alice", "Bob"]   # sorted, deduped
    assert jane.via_display == "Alice and Bob"

    # Unique people across all companies: Veeva 1 + Genentech 3 + Flatiron 1
    # + Google 1 + IQVIA 1 = 7 (NOT 8 — Jane is not double-counted).
    assert result.total_contacts == 7

    # Display name is a real original spelling, not the lowercased key.
    assert gen.display_name in {"Genentech", "Genentech, Inc."}
