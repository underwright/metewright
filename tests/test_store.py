from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from metewright.store import IdempotencyConflictError, LeaseUnavailableError, ObservationStore, SqliteStore, Store


def _obs(*, observation_id="obs-1", idempotency_key="k1", provider="p", account="a", seat="s", signal=None):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": idempotency_key,
        "observed_at": "2026-12-05T00:00:00Z",
        "identity": {"provider": provider, "account": account, "seat": seat},
        "provenance": {"source_type": "unit", "source": "test", "confidence": 1.0},
        "stale_after": "2026-12-05T00:01:00Z",
        "signal": signal or {"type": "seat_state", "value": "available"},
    }


def test_store_is_abc_and_sqlite_alias():
    assert issubclass(SqliteStore, Store)
    assert SqliteStore is ObservationStore
    with pytest.raises(TypeError):
        Store()  # type: ignore[abstract]


def test_ingest_and_journal_round_trip():
    store = SqliteStore(":memory:")
    try:
        result = store.ingest(_obs())
        assert result["duplicate"] is False
        assert result["sequence"] == 1

        dup = store.ingest(_obs())
        assert dup["duplicate"] is True
        assert dup["sequence"] == 1

        assert store.observation_count() == 1
        assert store.identity_keys() == {("p", "a", "s")}
        journal = store.journal()
        assert len(journal) == 1
        assert journal[0]["observation"]["observation_id"] == "obs-1"
        assert journal[0]["observation"]["signal"]["value"] == "available"

        by_identity = store.observations_for_identity("p", "a", "s")
        assert len(by_identity) == 1
        assert store.seat_observations()[("p", "a", "s")]["observation_count"] == 1
    finally:
        store.close()


def test_ingest_conflict_on_same_idempotency_key():
    store = SqliteStore(":memory:")
    try:
        store.ingest(_obs())
        bad = _obs(observation_id="obs-2", signal={"type": "seat_state", "value": "exhausted"})
        with pytest.raises(IdempotencyConflictError):
            store.ingest(bad)
    finally:
        store.close()


def test_lease_lifecycle_and_expiry():
    store = SqliteStore(":memory:")
    try:
        now = datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)
        lease = store.issue_lease("p", "a", "s", "h", {"unit": "requests", "amount": 1}, 60, now, remaining_capacity=10)
        assert lease["status"] == "active"
        allocation_id = lease["allocation_id"]

        got = store.get_allocation(allocation_id, now + timedelta(seconds=10))
        assert got["lease"]["status"] == "active"
        assert got["consumption"]["totals"] == []

        # negative: no capacity
        with pytest.raises(LeaseUnavailableError):
            store.issue_lease("p", "a", "s", "h2", None, 60, now, remaining_capacity=1)

        released = store.release_lease(allocation_id, now + timedelta(seconds=10))
        assert released["status"] == "released"
        assert released["duplicate"] is False

        # duplicate release
        released2 = store.release_lease(allocation_id, now + timedelta(seconds=11))
        assert released2["status"] == "released"
        assert released2["duplicate"] is True

        got2 = store.get_allocation(allocation_id, now + timedelta(seconds=10))
        assert got2["lease"]["status"] == "released"

        # expired lease
        lease2 = store.issue_lease("p", "a", "s", "h", None, 1, now, remaining_capacity=10)
        expired = store.get_allocation(lease2["allocation_id"], now + timedelta(seconds=5))
        assert expired["lease"]["status"] == "expired"
        assert store.active_leases(now + timedelta(seconds=5)) == []
    finally:
        store.close()


def test_record_consumption_and_unknown_allocation():
    store = SqliteStore(":memory:")
    try:
        now = datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)
        lease = store.issue_lease("p", "a", "s", None, None, 60, now, remaining_capacity=None)
        aid = lease["allocation_id"]
        report = {
            "allocation_id": aid,
            "reported_at": "2026-12-05T00:00:10Z",
            "unit": "requests",
            "amount": 2,
        }
        updated = store.record_consumption(aid, report)
        assert updated["accepted"] is True
        got = store.get_allocation(aid, now + timedelta(seconds=10))
        assert got["consumption"]["totals"][0]["amount"] == 2.0

        # negative: unknown allocation
        assert store.record_consumption("missing", report) is None
        assert store.release_lease("missing", now) is None
        assert store.get_allocation("missing", now) is None
    finally:
        store.close()


def test_concurrent_reads_and_writes_are_serialized():
    """Threaded service surface: concurrent readers/writers on one store must
    stay correct — no interleaved transactions, no lost or corrupted rows."""
    import threading

    store = SqliteStore(":memory:")
    errors = []

    def writer(offset):
        try:
            for index in range(25):
                store.ingest(_obs(observation_id=f"obs-{offset}-{index}", idempotency_key=f"k-{offset}-{index}"))
        except Exception as exc:  # pragma: no cover - failure path asserted below
            errors.append(exc)

    def reader():
        try:
            for _ in range(30):
                entries = store.journal()
                sequences = [entry["sequence"] for entry in entries]
                assert sequences == sorted(sequences), "journal order must be stable under concurrency"
                store.observations_for_identity("p", "a", "s")
                store.observation_count()
        except Exception as exc:  # pragma: no cover - failure path asserted below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(2)]
    threads += [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    try:
        assert not errors, f"threaded store use raised: {errors[0]!r}"
        assert store.observation_count() == 50
        journal_ids = [entry["observation"]["observation_id"] for entry in store.journal()]
        assert len(set(journal_ids)) == 50
    finally:
        store.close()


def test_payload_cache_returns_consistent_objects_and_prune_evicts(tmp_path):
    """The decoded-payload cache keys immutable rows by sequence: repeat reads
    are the same objects, and prune deletion drops cached memory."""
    db = tmp_path / "cache.db"
    store = SqliteStore(db)
    try:
        store.ingest(_obs())
        first = store.journal()[0]["observation"]
        second = store.journal()[0]["observation"]
        assert first is second, "cached repeat read must avoid re-decoding immutable payloads"
        assert store.observations_for_identity("p", "a", "s")[0] is first
        summary = store.prune(health_days=0, observation_days=0, rollup_days=0)
        # observation is days old against a zero-day horizon: deleted, cache evicted
        assert summary["observations_deleted"] == 1
        assert len(store._payload_cache) == 0
    finally:
        store.close()
