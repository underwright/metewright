from __future__ import annotations

import json
from pathlib import Path

import pytest

from metewright.validation import observation_schema, parse_time, validate_observation

ROOT = Path(__file__).resolve().parents[1]


def valid_obs():
    return json.loads((ROOT / "examples/observations/valid-quota-usage.json").read_text())


def test_parse_time_accepts_z_and_rejects_bad():
    assert parse_time("2026-12-05T00:00:00Z", "observed_at").tzinfo is not None
    with pytest.raises(ValueError):
        parse_time("not-a-time", "observed_at")
    with pytest.raises(ValueError):
        parse_time("2026-12-05T00:00:00", "observed_at")
    with pytest.raises(ValueError):
        parse_time(123, "observed_at")


def test_validate_observation_positive_and_negative():
    schema = observation_schema()
    assert "Metewright" in schema.get("title", "") or schema.get("$id")

    assert validate_observation(valid_obs()) == []

    bad = valid_obs()
    bad.pop("provenance")
    bad["stale_after"] = "2026-11-01T00:00:00Z"
    errors = validate_observation(bad)
    assert any("provenance" in e for e in errors)
    assert any("stale_after" in e for e in errors)
