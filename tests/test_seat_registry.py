from __future__ import annotations

import json

from metewright.api import register_seat
from metewright.collection import configured_collections
from metewright.service import disabled_seat_keys, seat_config_map, status_document
from metewright.store import SqliteStore


def _obs(*, observation_id="obs-1", idempotency_key="k1", provider="p", account="a", seat="s"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": idempotency_key,
        "observed_at": "2026-12-05T00:00:00Z",
        "identity": {"provider": provider, "account": account, "seat": seat},
        "provenance": {"kind": "probe", "source": "test"},
        "stale_after": "2026-12-05T00:01:00Z",
        "signal": {"type": "seat_state", "facts": {"state": "available"}},
    }


def test_upsert_seat_creates_and_preserves_on_update():
    store = SqliteStore(":memory:")
    row = store.upsert_seat(
        "newco",
        "default",
        "beta",
        capabilities={"model_tier": "medium"},
        plan={"tier": "team"},
        now="2026-12-11T00:00:00Z",
    )
    assert row["disabled"] is False
    assert row["created_at"] == "2026-12-11T00:00:00Z"

    updated = store.upsert_seat(
        "newco", "default", "beta", capabilities={"model_tier": "heavy"}, now="2026-12-11T01:00:00Z"
    )
    assert updated["capabilities"]["model_tier"] == "heavy"
    assert updated["plan"]["tier"] == "team"  # COALESCE keeps prior plan
    assert updated["created_at"] == "2026-12-11T00:00:00Z"
    assert updated["updated_at"] == "2026-12-11T01:00:00Z"
    assert len(store.registry_seats()) == 1
    store.close()


def test_registry_seats_normalizes_null_account_and_sorts():
    store = SqliteStore(":memory:")
    store.upsert_seat("zed", None, "one")
    store.upsert_seat("abc", "work", "two")
    rows = store.registry_seats()
    assert [(r["provider"], r["account"], r["seat"]) for r in rows] == [
        ("abc", "work", "two"),
        ("zed", None, "one"),
    ]
    store.close()


def test_set_seat_disabled_round_trip_and_missing():
    store = SqliteStore(":memory:")
    assert store.set_seat_disabled("nope", None, "x", True) is False
    store.upsert_seat("newco", None, "beta")
    assert store.set_seat_disabled("newco", None, "beta", True) is True
    assert store.registry_seats()[0]["disabled"] is True
    assert store.set_seat_disabled("newco", None, "beta", False) is True
    assert store.registry_seats()[0]["disabled"] is False
    store.close()


def test_delete_seat_returns_whether_row_existed():
    store = SqliteStore(":memory:")
    assert store.delete_seat("ghost", None, "none") is False
    store.upsert_seat("ephemeral", None, "tmp")
    assert store.delete_seat("ephemeral", None, "tmp") is True
    assert store.registry_seats() == []
    store.close()


def test_annotate_observation_and_annotations_readback():
    store = SqliteStore(":memory:")
    assert store.annotate_observation("obs-missing", "note") is False
    store.ingest(_obs())
    assert store.annotate_observation("obs-1", "seat-auth manually renewed", now="2026-12-11T00:00:00Z") is True
    assert store.annotate_observation("obs-1", "second note", now="2026-12-11T01:00:00Z") is True
    annotations = store.observation_annotations()
    assert [a["note"] for a in annotations["obs-1"]] == [
        "seat-auth manually renewed",
        "second note",
    ]
    store.close()


def test_rollups_for_identity_filters_range_and_account():
    store = SqliteStore(":memory:")
    store.connection.execute(
        """
        INSERT INTO metewright_observation_rollups (
            rollup_id, provider, account, seat, unit, window_kind, day,
            min_used, max_used, last_used, last_observed_at, limit_value,
            observation_count, rolled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "r1",
            "claude",
            "work",
            "primary",
            "requests",
            "weekly",
            "2026-12-01",
            70,
            90,
            80,
            "2026-12-01T23:00:00Z",
            100,
            4,
            "2026-12-02T00:00:00Z",
        ),
    )
    store.connection.execute(
        """
        INSERT INTO metewright_observation_rollups (
            rollup_id, provider, account, seat, unit, window_kind, day,
            min_used, max_used, last_used, last_observed_at, limit_value,
            observation_count, rolled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "r2",
            "claude",
            "work",
            "primary",
            "requests",
            "weekly",
            "2026-12-05",
            60,
            95,
            95,
            "2026-12-05T23:00:00Z",
            100,
            6,
            "2026-12-06T00:00:00Z",
        ),
    )
    store.connection.commit()
    rows = store.rollups_for_identity("claude", "work", "primary")
    assert [r["day"] for r in rows] == ["2026-12-01", "2026-12-05"]
    rows = store.rollups_for_identity("claude", "work", "primary", from_day="2026-12-02", to_day="2026-12-05")
    assert [r["day"] for r in rows] == ["2026-12-05"]
    assert store.rollups_for_identity("claude", "other", "primary") == []
    store.close()


def test_seat_config_map_merges_registry_and_marks_disabled():
    store = SqliteStore(":memory:")
    config = {
        "seats": [
            {"provider": "claude", "account": "work", "seat": "primary", "capabilities": {"model_tier": "heavy"}},
        ]
    }
    store.upsert_seat("newco", None, "beta", capabilities={"model_tier": "light"}, plan={"tier": "team"})
    store.upsert_seat("claude", "work", "primary", capabilities={"model_tier": "medium"})
    merged = seat_config_map(store, config)
    beta = merged[("newco", None, "beta")]
    assert beta["source"] == "registry" and beta["plan"]["tier"] == "team"
    claude = merged[("claude", "work", "primary")]
    assert claude["source"] == "config+registry" and claude["capabilities"]["model_tier"] == "medium"

    store.set_seat_disabled("newco", None, "beta", True)
    merged = seat_config_map(store, config)
    assert merged[("newco", None, "beta")]["disabled"] is True
    assert disabled_seat_keys(store) == {("newco", None, "beta")}
    store.close()


def test_status_document_includes_registry_and_marks_disabled():
    store = SqliteStore(":memory:")
    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    store.upsert_seat(
        "newco",
        "default",
        "beta",
        capabilities={"model_tier": "medium"},
        plan={"billing": {"amount": 12, "currency": "USD", "period": "monthly"}},
    )
    document = status_document(store, config)
    providers = {s["identity"]["provider"] for s in document["seats"]}
    assert providers == {"claude", "newco"}
    assert document["fleet"]["registry_seat_count"] == 1
    beta = next(s for s in document["seats"] if s["identity"]["provider"] == "newco")
    assert beta["source"] == "registry" and beta["capabilities"]["model_tier"] == "medium"
    assert beta["disabled"] is False
    assert document["fleet"]["cost"]["seats_priced"] == 1

    store.set_seat_disabled("newco", "default", "beta", True)
    document = status_document(store, config)
    assert {s["identity"]["provider"] for s in document["seats"]} == {"claude", "newco"}
    beta = next(s for s in document["seats"] if s["identity"]["provider"] == "newco")
    assert beta["state"] == "disabled"
    assert beta["disabled"] is True
    assert beta["availability"] == {"at": None, "basis": "operator_disabled"}
    assert beta["provenance"]["kind"] == "declared"
    assert beta["provenance"]["source"] == "seat-registry"
    assert document["fleet"]["cost"]["seats_priced"] == 0
    store.close()


def test_seat_registry_row_handles_json_and_null():
    from metewright.store import _seat_registry_row

    row = {
        "provider": "p",
        "account_key": "",
        "seat": "s",
        "capabilities": json.dumps({"a": 1}),
        "plan": None,
        "disabled": 1,
        "created_at": "t",
        "updated_at": "t2",
    }
    parsed = _seat_registry_row(row)
    assert parsed["account"] is None
    assert parsed["capabilities"] == {"a": 1}
    assert parsed["plan"] is None
    assert parsed["disabled"] is True


def test_configured_collections_skips_registry_disabled_and_reenabled_seat():
    store = SqliteStore(":memory:")
    config = {
        "seats": [
            {"provider": "fixture", "account": "default", "seat": "alpha", "probes": [{"name": "fixture"}]},
            {"provider": "fixture", "account": "default", "seat": "beta", "probes": [{"name": "fixture"}]},
        ]
    }
    store.upsert_seat("fixture", "default", "alpha")
    assert {task["options"]["seat"] for task in configured_collections(config, store)} == {"alpha", "beta"}

    store.set_seat_disabled("fixture", "default", "alpha", True)
    assert {task["options"]["seat"] for task in configured_collections(config, store)} == {"beta"}

    store.set_seat_disabled("fixture", "default", "alpha", False)
    assert {task["options"]["seat"] for task in configured_collections(config, store)} == {"alpha", "beta"}
    store.close()


def test_register_seat_reports_collection_readiness():
    store = SqliteStore(":memory:")
    config = {"seats": []}
    response, status, error = register_seat(
        store, config, {"provider": "fixture", "account": "default", "seat": "alpha"}
    )
    assert error is None
    assert status == 201
    assert response["collecting"] is False
    assert "no probe bindings" in response["collection_note"]

    config["seats"].append(
        {"provider": "fixture", "account": "default", "seat": "alpha", "probes": [{"name": "fixture"}]}
    )
    response, status, error = register_seat(
        store, config, {"provider": "fixture", "account": "default", "seat": "alpha"}
    )
    assert error is None
    assert status == 200
    assert response["collecting"] is True
    assert response["collection_note"] is None

    response, status, error = register_seat(
        store,
        config,
        {"provider": "fixture", "account": "default", "seat": "alpha", "disabled": True},
    )
    assert error is None
    assert status == 200
    assert response["disabled"] is True
    assert response["collecting"] is False
    assert "disabled" in response["collection_note"]

    response, status, error = register_seat(
        store,
        config,
        {"provider": "fixture", "account": "default", "seat": "unbound", "disabled": True},
    )
    assert error is None
    assert status == 201
    assert "disabled" in response["collection_note"]
    assert "no probe bindings" in response["collection_note"]
    store.close()
