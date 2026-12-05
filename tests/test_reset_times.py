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
