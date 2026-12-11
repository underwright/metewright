from metewright.api import all_identity_keys
from metewright.seats import (
    disable_seat,
    disabled_identity_keys,
    effective_config,
    effective_seats,
    hard_delete_seat,
    upsert_seat,
    validate_annotation,
    validate_seat_document,
)
from metewright.service import status_document
from metewright.store import SqliteStore


def _obs(provider, account, seat, observation_id="obs-1"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": observation_id,
        "observed_at": "2026-12-05T00:00:00Z",
        "identity": {"provider": provider, "account": account, "seat": seat},
        "provenance": {"kind": "probe", "source": "test"},
        "stale_after": "2026-12-05T00:01:00Z",
        "signal": {"type": "seat_state", "value": "available"},
    }


CONFIG = {
    "schema_version": "metewright.config.v1",
    "seats": [{"provider": "c", "account": "a", "seat": "s", "node": "n"}],
}


def test_validate_seat_document_accepts_and_rejects():
    assert validate_seat_document({"provider": "p", "seat": "s", "capabilities": {"model_tier": "heavy"}}) == []
    assert validate_seat_document({"provider": "p"})
    assert validate_seat_document({"provider": "p", "seat": "s", "capabilities": {"context_tokens": 0}})
    assert validate_seat_document({"provider": "p", "seat": "s", "metadata": {"password": "x"}})
    assert validate_seat_document({"provider": "p", "seat": "s", "probes": []})
    assert validate_seat_document({"provider": "p/x", "seat": "s"})
    assert validate_seat_document([])


def test_registry_round_trip_and_precedence():
    store = SqliteStore(":memory:")
    assert effective_config(CONFIG, store) is CONFIG
    record = upsert_seat(store, CONFIG, {"provider": "r", "seat": "x", "capabilities": {"model_tier": "light"}})
    assert record["created"] is True and record["account"] is None
    again = upsert_seat(store, CONFIG, {"provider": "r", "seat": "x", "capabilities": {"model_tier": "heavy"}})
    assert again["created"] is False and again["created_at"] == record["created_at"]
    overlay = upsert_seat(store, CONFIG, {"provider": "c", "account": "a", "seat": "s", "plan": "max"})
    assert overlay["created"] is True
    seats = {(s["provider"], s.get("account"), s["seat"]): s for s in effective_seats(CONFIG, store)}
    assert seats[("r", None, "x")]["capabilities"] == {"model_tier": "heavy"}
    assert seats[("c", "a", "s")]["node"] == "n" and seats[("c", "a", "s")]["plan"] == "max"


def test_disable_hides_seat_but_keeps_history():
    store = SqliteStore(":memory:")
    store.ingest(_obs("c", "a", "s"))
    disable_seat(store, CONFIG, "c", "a", "s")
    assert disabled_identity_keys(store) == {("c", "a", "s")}
    assert effective_seats(CONFIG, store) == []
    assert ("c", "a", "s") not in all_identity_keys(store, CONFIG)
    status = status_document(store, CONFIG)
    assert status["seats"] == [] and status["fleet"]["disabled_seat_count"] == 1
    assert len(store.observations_for_identity("c", "a", "s")) == 1
    assert hard_delete_seat(store, "c", "a", "s") == (False, "seat_has_observations")


def test_hard_delete_without_history_and_annotations():
    store = SqliteStore(":memory:")
    upsert_seat(store, CONFIG, {"provider": "r", "seat": "x"})
    assert hard_delete_seat(store, "r", None, "x") == (True, None)
    assert hard_delete_seat(store, "r", None, "x") == (False, "seat_not_registered")
    store.ingest(_obs("c", "a", "s"))
    assert store.observation_exists("obs-1") and not store.observation_exists("nope")
    note = store.add_annotation("obs-1", "renewed", "ops")
    assert note["annotation_id"] and store.annotations("obs-1")[0]["note"] == "renewed"
    assert store.annotations("other") == [] and len(store.annotations()) == 1
    assert validate_annotation({"observation_id": "obs-1", "note": "ok"}) == []
    assert validate_annotation({"observation_id": "obs-1", "note": " "})
