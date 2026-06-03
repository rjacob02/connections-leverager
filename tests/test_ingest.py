"""Tests for step 2: CSV ingestion + normalization + grouping.

Run with:  venv/bin/pytest -q
Uses the synthetic fixtures in tests/fixtures/ (no real personal data).
"""
from pathlib import Path

import ingest
from ingest import normalize_company, resolve_company

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURES_NORM = Path(__file__).parent / "fixtures_norm"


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


# --- normalization: qualifier stripping ------------------------------------
def test_strips_branch_and_parenthetical_qualifiers():
    # Branch/region qualifier after a space-delimited separator is dropped.
    assert normalize_company("Initech - North American Branch") == normalize_company("Initech")
    assert normalize_company("Acme (EMEA)") == "acme"
    assert normalize_company("Globex | APAC Division") == "globex"
    # Intra-word hyphens are preserved (no surrounding spaces).
    assert normalize_company("Mercedes-Benz") == "mercedes-benz"
    # A name that is *only* a qualifier shouldn't vanish.
    assert normalize_company("- Foo") is not None


# --- alias map -------------------------------------------------------------
def test_alias_map_resolution(tmp_path):
    alias_file = tmp_path / "company_aliases.json"
    alias_file.write_text(
        '{"Purdue": "Purdue Pharma", "Purdue Pharmaceuticals": "Purdue Pharma"}'
    )
    aliases = ingest.load_aliases(alias_file)

    # Both variants resolve to the same canonical key AND display name.
    k1, d1, a1 = resolve_company("Purdue", aliases)
    k2, d2, a2 = resolve_company("Purdue Pharmaceuticals", aliases)
    assert k1 == k2
    assert d1 == d2 == "Purdue Pharma"
    assert a1 and a2          # both came from the alias map

    # Without aliases, the two stay distinct.
    assert resolve_company("Purdue")[0] != resolve_company("Purdue Pharmaceuticals")[0]


def test_qualifier_merge_and_alias_merge_in_folder(tmp_path):
    # Qualifier-strip merges Initech variants automatically (no alias needed).
    no_alias = ingest.ingest_folder(FIXTURES_NORM)
    initech = no_alias.companies[normalize_company("Initech")]
    assert len(initech.contacts) == 2          # Liu + Priya
    assert initech.display_name == "Initech"   # cleanest spelling wins, not the branch one

    # With an alias, Purdue + Purdue Pharmaceuticals collapse into one group.
    aliases = {
        normalize_company("Purdue"): "Purdue Pharma",
        normalize_company("Purdue Pharmaceuticals"): "Purdue Pharma",
        normalize_company("Purdue Pharma"): "Purdue Pharma",
    }
    aliased = ingest.ingest_folder(FIXTURES_NORM, aliases=aliases)
    purdue = aliased.companies[normalize_company("Purdue Pharma")]
    assert purdue.display_name == "Purdue Pharma"
    assert len(purdue.contacts) == 2           # Nina + Omar


# --- duplicate detector ----------------------------------------------------
def test_find_possible_duplicates_flags_prefix_variants():
    result = ingest.ingest_folder(FIXTURES_NORM)   # no aliases -> Purdue split in two
    dups = ingest.find_possible_duplicates(result)
    pairs = {tuple(sorted((d.display_a, d.display_b))) for d in dups}
    assert ("Purdue", "Purdue Pharmaceuticals") in pairs
