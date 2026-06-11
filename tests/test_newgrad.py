"""Tests for the free New-Grad-Positions GitHub source (newgrad.py).

All offline: the network layer is injected, so no real download happens.
"""
import json

import newgrad


def test_is_us_location_keeps_us_and_ambiguous():
    assert newgrad.is_us_location(["Austin, TX"])
    assert newgrad.is_us_location(["Remote in USA"])
    assert newgrad.is_us_location(["United States"])
    assert newgrad.is_us_location(["NYC"])          # bare US shorthand
    assert newgrad.is_us_location(["SF"])
    assert newgrad.is_us_location(["Remote"])        # ambiguous -> keep
    assert newgrad.is_us_location([])                # unknown -> keep
    # multi-location with at least one US option is kept
    assert newgrad.is_us_location(["London, UK", "New York, NY"])


def test_is_us_location_drops_clearly_foreign():
    assert not newgrad.is_us_location(["London, UK"])
    assert not newgrad.is_us_location(["Toronto, ON, Canada"])
    assert not newgrad.is_us_location(["Bangalore, India"])
    assert not newgrad.is_us_location(["Montreal, QC, Canada"])


SAMPLE = [
    {"company_name": "Acme", "title": "Software Engineer, New Grad",
     "url": "https://acme.com/jobs/1", "locations": ["Austin, TX"],
     "active": True, "is_visible": True, "date_posted": 1760568390, "source": "Simplify"},
    {"company_name": "Globex", "title": "Frontend Engineer",
     "url": "https://globex.co.uk/jobs/2", "locations": ["London, UK"],
     "active": True, "is_visible": True, "date_posted": 1760568390},   # foreign -> dropped
    {"company_name": "Initech", "title": "Data Analyst",
     "url": "https://initech.com/jobs/3", "locations": ["NYC"],
     "active": False, "is_visible": True, "date_posted": 1760568390},  # inactive -> dropped
    {"company_name": "Hooli", "title": "ML Engineer",
     "url": "https://hooli.com/jobs/4", "locations": ["SF"],
     "active": True, "is_visible": False, "date_posted": 1760568390},  # hidden -> dropped
    {"company_name": "", "title": "Mystery", "url": "https://x.com/5",
     "locations": ["Remote"], "active": True, "is_visible": True},      # no company -> dropped
    {"company_name": "Acme", "title": "Software Engineer, New Grad",
     "url": "https://acme.com/jobs/1", "locations": ["Austin, TX"],
     "active": True, "is_visible": True, "date_posted": 1760568390},   # dup url -> deduped
]


def test_active_us_postings_filters_and_dedups():
    postings = newgrad.active_us_postings(SAMPLE)
    assert [p.company for p in postings] == ["Acme"]   # only the one valid, deduped
    p = postings[0]
    assert p.url == "https://acme.com/jobs/1"
    assert p.employer == "Acme"
    assert p.source == "newgrad"
    assert p.location == "Austin, TX"
    assert p.posted_at == "2025-10-15"   # epoch -> ISO date (UTC)


def test_active_us_postings_age_cutoff():
    base = 1760568390   # the SAMPLE postings' date_posted (2025-10-15)
    now = base + 100 * 86400   # pretend "now" is 100 days later

    # 60-day window excludes the 100-day-old role; 200-day window keeps it.
    assert newgrad.active_us_postings(SAMPLE, max_age_days=60, now_epoch=now) == []
    kept = newgrad.active_us_postings(SAMPLE, max_age_days=200, now_epoch=now)
    assert [p.company for p in kept] == ["Acme"]
    # No cutoff keeps it regardless.
    assert len(newgrad.active_us_postings(SAMPLE, max_age_days=None, now_epoch=now)) == 1


def test_fetch_listings_uses_injected_getter():
    calls = {}

    def fake_get(url):
        calls["url"] = url
        return json.dumps(SAMPLE)

    listings = newgrad.fetch_listings(get_text=fake_get)
    assert calls["url"] == newgrad.LISTINGS_URL
    assert len(listings) == len(SAMPLE)


def test_to_posting_skips_incomplete():
    assert newgrad._to_posting({"title": "x", "url": "y"}) is None        # no company
    assert newgrad._to_posting({"company_name": "A", "url": "y"}) is None  # no title
    assert newgrad._to_posting({"company_name": "A", "title": "x"}) is None  # no url
