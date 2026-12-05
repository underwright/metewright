from __future__ import annotations

import json
from pathlib import Path

from metewright.ingest import ingest_validated
from metewright.service import status_document
from metewright.store import SqliteStore

ROOT = Path(__file__).resolve().parents[1]


def _obs(**overrides):
    obs = json.loads((ROOT / "examples/observations/valid-quota-usage.json").read_text())
    obs.update(overrides)
    return obs


def test_ingest_validated_positive_and_negative():
    store = SqliteStore(":memory:")
    try:
        ok = ingest_validated(store, _obs())
        assert ok["accepted"] is True
        assert ok["duplicate"] is False

        dup = ingest_validated(store, _obs())
        assert dup["accepted"] is True
        assert dup["duplicate"] is True

        bad = _obs(observation_id="obs-2", idempotency_key="k2")
        bad.pop("provenance")
        rejected = ingest_validated(store, bad)
        assert rejected["accepted"] is False
        assert rejected["errors"]

        # conflict: same idempotency key, different payload
        conflict = _obs()
        conflict["signal"] = {"type": "seat_state", "facts": {"state": "exhausted"}}
        c = ingest_validated(store, conflict)
        assert c["accepted"] is False
    finally:
        store.close()


def test_status_document_empty_and_with_observation():
    store = SqliteStore(":memory:")
    try:
        identity = {"provider": "claude", "account": "work", "seat": "primary"}
        empty = status_document(store, {"seats": [identity]})
        assert empty["schema_version"] == "metewright.status.v1"
        assert empty["fleet"]["configured_seat_count"] == 1
        assert empty["seats"][0]["state"] == "unknown"

        ingest_validated(store, _obs())
        doc = status_document(store, {"seats": [identity]})
        assert doc["fleet"]["observation_count"] == 1
        assert doc["seats"][0]["observation_count"] == 1
    finally:
        store.close()
