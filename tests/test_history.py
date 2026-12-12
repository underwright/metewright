from __future__ import annotations

from metewright.cli import _history_readings
from metewright.ingest import ingest_validated
from metewright.probes import base_observation
from metewright.service import window_label as _window_label
from metewright.store import SqliteStore

IDENTITY = {"provider": "claude", "account": "work", "seat": "primary"}


def _options():
    return {**IDENTITY, "observed_at": "2026-12-05T10:00:00Z", "stale_seconds": 900}


def _quota_signal(duration="PT5H", limit_kind="session", used=40):
    return {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": duration},
        "facts": {"used": used, "limit": 100, "limit_kind": limit_kind, "reset_at": "2026-12-05T12:00:00Z"},
    }


def _seat_state_signal():
    return {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available", "reset_at": None}}


def test_history_retains_each_capture_with_repeated_source_timestamp():
    store = SqliteStore(":memory:")
    try:
        first = base_observation(_options(), _quota_signal(), "probe", "test-probe")
        second = base_observation(_options(), _quota_signal(), "probe", "test-probe")

        assert first["observed_at"] == second["observed_at"]
        assert first["idempotency_key"] != second["idempotency_key"]
        assert ingest_validated(store, first)["accepted"]
        assert ingest_validated(store, second)["accepted"]

        document = _history_readings(store)

        assert document["schema_version"] == "metewright.history.v1"
        assert document["count"] == 2
        assert len({row["sequence"] for row in document["readings"]}) == 2
        assert all(row["captured_at"] for row in document["readings"])
        assert {row["observed_at"] for row in document["readings"]} == {"2026-12-05T10:00:00Z"}
    finally:
        store.close()


def test_history_lists_every_window_and_filters():
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, base_observation(_options(), _quota_signal(), "probe", "test-probe"))["accepted"]
        assert ingest_validated(
            store, base_observation(_options(), _quota_signal("P7D", "weekly_all", 90), "probe", "test-probe")
        )["accepted"]

        document = _history_readings(store, provider="claude", seat="primary")
        assert document["count"] == 2
        assert {row["window_label"] for row in document["readings"]} == {"PT5H/session", "P7D/weekly_all"}

        assert _history_readings(store, provider="codex")["count"] == 0
        assert _history_readings(store, since="2099-01-01T00:00:00Z")["count"] == 0
        assert _history_readings(store, until="2000-01-01T00:00:00Z")["count"] == 0
    finally:
        store.close()


def test_history_defaults_to_quota_usage_only():
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, base_observation(_options(), _seat_state_signal(), "probe", "test-probe"))[
            "accepted"
        ]

        assert _history_readings(store)["count"] == 0
        state = _history_readings(store, signal_type="seat_state")
        assert state["count"] == 1
        assert state["readings"][0]["window_label"] == "-"
    finally:
        store.close()


def test_window_label_prefers_duration_kind_format():
    assert _window_label(_quota_signal()) == "PT5H/session"
    assert _window_label({"facts": {"model": "opus"}, "window": {"duration": "P7D"}}) == "P7D/opus"
    assert _window_label({"facts": {}, "window": {"duration": "PT5H", "kind": "rolling"}}) == "PT5H"
