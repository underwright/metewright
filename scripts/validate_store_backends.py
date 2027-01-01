#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.model_catalog import validate_catalog_import, validate_override_request  # noqa: E402
from metewright.portfolio import validate_entitlement_request, validate_member_request  # noqa: E402
from metewright.store import (  # noqa: E402
    IdempotencyConflictError,
    PgStore,
    SqliteStore,
    open_store,
)

OBS = {
    "schema_version": "metewright.observation.v1",
    "observation_id": "obs-1",
    "idempotency_key": "k1",
    "identity": {"provider": "p", "account": "a", "seat": "s", "observer": {"node": None, "harness": None}},
    "provenance": {"kind": "manual", "source": "test"},
    "observed_at": "2026-01-01T00:00:00Z",
    "stale_after": "2026-01-01T01:00:00Z",
    "signal": {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available", "reset_at": None}},
}


def ok(name: str, cond: bool, detail: str = "") -> None:
    status = "PASS" if cond else "FAIL"
    msg = f"{status} {name}"
    if detail:
        msg += f" - {detail}"
    print(msg)
    if not cond:
        raise SystemExit(1)


def run(*args: str) -> subprocess.CompletedProcess[str]:
    py = ROOT / ".venv" / "bin" / "python"
    exe = str(py) if py.exists() else sys.executable
    return subprocess.run([exe, "-m", "metewright", *args], cwd=ROOT, text=True, capture_output=True)


def exercise_store(store, label: str) -> None:
    r1 = store.ingest(dict(OBS))
    ok(f"{label}: first ingest accepted", r1["duplicate"] is False)
    r2 = store.ingest(dict(OBS))
    ok(f"{label}: duplicate idempotent", r2["duplicate"] is True and r2["sequence"] == r1["sequence"])
    conflict = dict(OBS)
    conflict["observation_id"] = "obs-2"
    conflict["signal"] = {
        "type": "seat_state",
        "unit": None,
        "window": None,
        "facts": {"state": "exhausted", "reset_at": None},
    }
    try:
        store.ingest(conflict)
        ok(f"{label}: idempotency conflict rejected", False, "expected IdempotencyConflictError")
    except IdempotencyConflictError:
        ok(f"{label}: idempotency conflict rejected", True)
    ok(f"{label}: journal has one row", store.observation_count() == 1 and len(store.journal()) == 1)

    errors, member = validate_member_request({"tenant_id": "factory", "member_id": "member-a"})
    ok(f"{label}: portfolio member contract valid", errors == [])
    store.upsert_portfolio_member(member)
    errors, entitlement = validate_entitlement_request(
        {
            "tenant_id": "factory",
            "entitlement_id": "ent-a",
            "owner_member_id": "member-a",
            "provider": "p",
            "account": "a",
            "seat": "s",
        }
    )
    ok(f"{label}: portfolio entitlement contract valid", errors == [])
    row = store.upsert_portfolio_entitlement(entitlement)
    ok(
        f"{label}: portfolio entitlement/pool round-trip",
        row["owner_member_id"] == "member-a" and len(row["pools"]) == 1,
    )
    provenance = {
        "kind": "declared",
        "source": "store-backend-fixture",
        "source_url": "https://example.invalid/store-backend-catalog",
        "fetched_at": "2026-12-01T00:00:00Z",
        "effective_date": "2026-12-01",
    }
    catalog_errors, catalog = validate_catalog_import(
        {
            "schema_version": "metewright.model-catalog-import.v1",
            "source": {
                "adapter": "provider-docs",
                "source_url": "https://example.invalid/store-backend-catalog",
                "fetched_at": "2026-12-01T00:00:00Z",
            },
            "candidates": [
                {
                    "provider": "p",
                    "route": "subscription",
                    "deployment": "fixture",
                    "model": {"id": "model-a", "version": "1"},
                    "harness": {"id": "harness-a", "version": "1"},
                    "entitlement": {"provider": "p", "account": "a", "seat": "s"},
                    "configuration": {},
                    "lifecycle": "current",
                    "fields": {"context_tokens": {"value": 128000, "provenance": provenance}},
                }
            ],
        }
    )
    ok(f"{label}: catalog import contract valid", catalog_errors == [])
    snapshot = store.import_catalog(catalog)
    duplicate_snapshot = store.import_catalog(catalog)
    ok(
        f"{label}: catalog snapshot immutable/idempotent",
        snapshot["imported"] is True
        and duplicate_snapshot["duplicate"] is True
        and len(store.catalog_candidates()) == 1,
    )
    override_errors, override = validate_override_request(
        {
            "schema_version": "metewright.model-catalog-override.v1",
            "tenant_id": "factory",
            "candidate_key": catalog["candidates"][0]["candidate_key"],
            "fields": {
                "price_input_usd_per_mtok": {
                    "value": 1.25,
                    "provenance": {**provenance, "kind": "override"},
                }
            },
        }
    )
    ok(f"{label}: catalog override contract valid", override_errors == [])
    stored_override = store.append_catalog_override(override)
    ok(
        f"{label}: catalog override append-versioned",
        stored_override["sequence"] >= 1 and len(store.catalog_overrides("factory")) >= 1,
    )

    migrated = store.ensure_portfolio_seat("legacy", "a", "legacy-seat")
    again = store.ensure_portfolio_seat("legacy", "a", "legacy-seat")
    ok(
        f"{label}: canonical seat migration idempotent",
        migrated["entitlement_id"] == again["entitlement_id"] and len(store.portfolio_entitlements("default")) == 1,
    )


def main() -> None:
    db = ROOT / "build" / "validate-store-backends.db"
    db.parent.mkdir(exist_ok=True)
    if db.exists():
        db.unlink()

    # Positive: sqlite backend selected by config and works.
    config = {"store": {"backend": "sqlite", "db_path": str(db), "table_prefix": "metewright_"}}
    store = open_store(config)
    try:
        exercise_store(store, "sqlite")
    finally:
        store.close()

    # Positive: prefixed tables coexist with another prefix in same sqlite DB.
    other = SqliteStore(db, table_prefix="otherapp_")
    try:
        ok("coexist: other prefix starts empty", other.observation_count() == 0)
        exercise_store(other, "otherapp sqlite prefix")
    finally:
        other.close()
    conn = sqlite3.connect(db)
    try:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    for name in (
        "metewright_observations",
        "metewright_allocations",
        "metewright_allocation_consumption_reports",
        "metewright_portfolio_members",
        "metewright_portfolio_entitlements",
        "metewright_portfolio_pools",
        "metewright_portfolio_collectors",
        "metewright_portfolio_policies",
        "metewright_portfolio_events",
        "metewright_catalog_snapshots",
        "metewright_catalog_candidates",
        "metewright_catalog_overrides",
        "otherapp_observations",
        "otherapp_allocations",
        "otherapp_allocation_consumption_reports",
    ):
        ok(f"coexist: table present {name}", name in names)
    ok("coexist: no unprefixed collision tables created", "observations" not in names)

    # Negative: bad prefix / backend rejected.
    for bad, label in [
        ({"store": {"backend": "sqlite", "table_prefix": "1bad"}}, "prefix"),
        ({"store": {"backend": "nope"}}, "backend"),
        ({"store": {"backend": "postgres"}}, "missing dsn"),
    ]:
        try:
            open_store(bad)
            ok(f"negative: invalid {label} rejected", False)
        except (ValueError, ImportError) as exc:
            ok(f"negative: invalid {label} rejected", True, str(exc))

    # CLI wiring smoke (sqlite config).
    cfg_path = ROOT / "build" / "validate-store-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "store": {"backend": "sqlite", "db_path": str(db), "table_prefix": "metewright_"},
                "seats": [],
            }
        ),
        encoding="utf-8",
    )
    r = run("status", "--db", str(db), "--config", str(cfg_path))
    ok("cli status works with store config", r.returncode == 0, r.stderr.strip())

    dsn = os.environ.get("METEWRIGHT_TEST_POSTGRES_DSN")
    if dsn:
        prefix = os.environ.get("METEWRIGHT_TEST_TABLE_PREFIX", "metewright_test_")
        pg = PgStore(dsn, table_prefix=prefix)
        try:
            # clean only our test-prefixed tables
            for t in (
                "allocation_consumption_reports",
                "allocations",
                "observations",
                "portfolio_collectors",
                "portfolio_policies",
                "portfolio_pools",
                "portfolio_entitlements",
                "portfolio_members",
                "portfolio_events",
                "catalog_overrides",
                "catalog_candidates",
                "catalog_snapshots",
            ):
                pg._exec(f"DELETE FROM {pg._t(t)}")
            pg.connection.commit()
            exercise_store(pg, f"postgres ({prefix})")
        finally:
            pg.close()
        print("INFO postgres contract exercised (METEWRIGHT_TEST_POSTGRES_DSN set).")
    else:
        print("INFO postgres DSN not set; skipped live PgStore contract (set METEWRIGHT_TEST_POSTGRES_DSN to run).")

    print("All store backend validation checks passed.")


if __name__ == "__main__":
    main()
