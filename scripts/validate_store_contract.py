#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from metewright.store import IdempotencyConflictError, ObservationStore, SqliteStore, Store


def ok(name: str, cond: bool, detail: str = "") -> None:
    status = "PASS" if cond else "FAIL"
    msg = f"{status} {name}"
    if detail:
        msg += f" - {detail}"
    print(msg)
    if not cond:
        raise SystemExit(1)


def main() -> None:
    # Positive: concrete store satisfies the ABC contract and basic operations work.
    ok("SqliteStore is Store subclass", issubclass(SqliteStore, Store))
    ok("ObservationStore is SqliteStore alias-compatible", SqliteStore is ObservationStore)

    store = SqliteStore(":memory:")
    try:
        obs = {
            "schema_version": "metewright.observation.v1",
            "observation_id": "obs-1",
            "idempotency_key": "k1",
            "observed_at": "2026-12-05T00:00:00Z",
            "identity": {"provider": "p", "account": "a", "seat": "s"},
            "provenance": {"source_type": "unit", "source": "test", "confidence": 1.0},
            "stale_after": "2026-12-05T00:01:00Z",
            "signal": {"type": "seat_state", "value": "available"},
        }
        first = store.ingest(obs)
        second = store.ingest(obs)
        ok("ingest stores observation", first["duplicate"] is False)
        ok("idempotent ingest reports duplicate", second["duplicate"] is True)
        ok("observation_count reflects one record", store.observation_count() == 1)
        ok("identity_keys contains identity", store.identity_keys() == {("p", "a", "s")})
    finally:
        store.close()

    # Negative: ABC cannot be instantiated directly / incomplete impl rejected.
    try:
        Store()  # type: ignore[abstract]
        ok("abstract Store cannot be instantiated", False, "expected TypeError")
    except TypeError:
        ok("abstract Store cannot be instantiated", True)

    class IncompleteStore(Store):
        pass

    try:
        IncompleteStore()  # type: ignore[abstract]
        ok("incomplete Store implementation rejected", False, "expected TypeError")
    except TypeError:
        ok("incomplete Store implementation rejected", True)

    # Negative: idempotency key conflict is rejected.
    store2 = SqliteStore(":memory:")
    try:
        base = {
            "schema_version": "metewright.observation.v1",
            "observation_id": "obs-2",
            "idempotency_key": "same-key",
            "observed_at": "2026-12-05T00:00:00Z",
            "identity": {"provider": "p", "account": "a", "seat": "s"},
            "provenance": {"source_type": "unit", "source": "test", "confidence": 1.0},
            "stale_after": "2026-12-05T00:01:00Z",
            "signal": {"type": "seat_state", "value": "available"},
        }
        store2.ingest(base)
        bad = dict(base)
        bad["observation_id"] = "obs-3"
        bad["signal"] = {"type": "seat_state", "value": "exhausted"}
        try:
            store2.ingest(bad)
            ok("idempotency conflict rejected", False, "expected IdempotencyConflictError")
        except IdempotencyConflictError:
            ok("idempotency conflict rejected", True)
    finally:
        store2.close()

    print("All store contract checks passed.")


if __name__ == "__main__":
    main()
