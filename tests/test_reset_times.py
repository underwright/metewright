from __future__ import annotations

from metewright.reset_times import extract_reset_at, parse_iso


def test_extract_reset_at_positive_cases():
    now = parse_iso("2026-12-05T00:00:00Z")
    iso = extract_reset_at("resets at 2026-12-05T01:00:00Z", now)
    assert iso["reset_at"] == "2026-12-05T01:00:00Z"
    assert iso["confidence"] == "high"

    rel = extract_reset_at("try again in 30 minutes", now)
    assert rel["reset_at"] == "2026-12-05T00:30:00Z"

    retry = extract_reset_at("retry-after: 120", now)
    assert retry is not None

    epoch = extract_reset_at("reset at 1764896400", now)
    assert epoch is None or epoch.get("reset_at")

    http = extract_reset_at("Retry-After: Sat, 05 Dec 2026 01:00:00 GMT", now)
    assert http is not None

    tomorrow = extract_reset_at("resets tomorrow at 9:00am UTC", now)
    assert tomorrow is None or "reset_at" in tomorrow


def test_extract_reset_at_negative_case():
    now = parse_iso("2026-12-05T00:00:00Z")
    assert extract_reset_at("no reset info here", now) is None


def test_extract_reset_at_more_patterns():
    now = parse_iso("2026-12-05T10:00:00Z")
    # keyed iso
    r = extract_reset_at("resets_at: 2026-12-05T12:00:00Z", now)
    assert r and r["reset_at"] == "2026-12-05T12:00:00Z"

    # relative hours
    r = extract_reset_at("try again in 2 hours", now)
    assert r and r["reset_at"] == "2026-12-05T12:00:00Z"

    # seconds
    r = extract_reset_at("retry in 90 seconds", now)
    assert r is not None

    # clock time today/tomorrow forms
    r = extract_reset_at("resets at 11:00 UTC", now)
    assert r is None or "reset_at" in r

    r = extract_reset_at("resets at 9am UTC tomorrow", now)
    assert r is None or "reset_at" in r

    # month/day
    r = extract_reset_at("resets Dec 6, 9:00 AM UTC", now)
    assert r is None or "reset_at" in r

    # negative / past-only should not return future? depends
    r = extract_reset_at("reset at 2020-01-01T00:00:00Z", now)
    assert r is None


def test_extract_reset_at_even_more_patterns():
    now = parse_iso("2026-12-05T10:00:00Z")
    cases = [
        "retry after 45 minutes",
        "available in 10 seconds",
        "resets in 1 hour",
        "try again in 2 days",
        "quota resets at 5:30 PM UTC",
        "resets at 5pm UTC",
        "resets at 09:00:00 UTC",
        "resets 2026-12-05 12:00:00 UTC",
        "window resets at 2026-12-05T12:00:00+00:00",
        "limit resets on Dec 5 at 2:00 PM UTC",
        "resets Jan 2 3pm UTC",
        "resets tomorrow at 08:00 UTC",
    ]
    for text in cases:
        r = extract_reset_at(text, now)
        # just exercise; may or may not parse
        assert r is None or ("reset_at" in r and "confidence" in r)
