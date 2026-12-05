from __future__ import annotations

import json
from pathlib import Path

from metewright.derive import derive_state, freshness_document, parse_time, snapshot_document

ROOT = Path(__file__).resolve().parents[1]


def obs(signal_type, facts, observed_at="2026-12-05T00:00:00Z", stale_after="2026-12-05T01:00:00Z"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"o-{signal_type}-{observed_at}",
        "idempotency_key": f"k-{signal_type}-{observed_at}-{facts}",
        "observed_at": observed_at,
        "stale_after": stale_after,
        "identity": {"provider": "p", "account": "a", "seat": "s"},
        "provenance": {"kind": "probe", "source": "test", "confidence": 1.0},
        "signal": {"type": signal_type, "facts": facts},
    }


def test_derive_state_available_exhausted_unknown_stale():
    now = parse_time("2026-12-05T00:30:00Z")
    assert derive_state([obs("seat_state", {"state": "available"})], now)["state"] == "available"
    assert derive_state([obs("seat_state", {"state": "exhausted"})], now)["state"] == "exhausted"
    assert derive_state([], now)["state"] == "unknown"

    stale = derive_state([obs("seat_state", {"state": "available"}, stale_after="2026-12-05T00:10:00Z")], now)
    assert stale["state"] == "unknown"


def test_snapshot_and_freshness_document():
    now = parse_time("2026-12-05T00:30:00Z")
    observations = [
        obs("seat_state", {"state": "available"}),
        {
            **obs("quota_usage", {"used": 75, "limit": 100, "reset_at": "2026-12-05T01:00:00Z"}),
            "observation_id": "o-quota",
            "idempotency_key": "k-quota",
        },
    ]
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, observations, now)
    assert snap["schema_version"] == "metewright.snapshot.v1"
    assert snap["state"]["value"] in {"available", "exhausted", "unknown", "constrained"}
    fresh = freshness_document(snap, now)
    assert "age_seconds" in fresh


def test_derivation_fixtures_smoke():
    fixtures = sorted((ROOT / "examples" / "derivation").glob("*.json"))
    assert fixtures
    for path in fixtures:
        data = json.loads(path.read_text())
        now = parse_time(data["now"])
        result = derive_state(data["observations"], now)
        assert result["state"] == data["expect"]["state"]
