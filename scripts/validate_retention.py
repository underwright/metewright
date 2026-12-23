#!/usr/bin/env python3
"""Post-deploy validator for metewright retention/rollup (gh-71).

Cases:
  1. positive: old collector_health rows are pruned, old quota_usage rows are
     rolled up into daily aggregates, recent rows survive.
  2. negative: --dry-run reports eligibility but deletes nothing.
  3. positive: a prune_run audit observation is journaled after a real prune.
  4. negative: the observations append-only trigger is restored after prune
     (direct DELETE must still be rejected).

Requirements: metewright installed (pip install -e .) — run from the repo root.
Exits non-zero on any failure.
"""

import json
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


def main() -> int:
    try:
        from metewright.probes import base_observation
        from metewright.store import ObservationStore
    except ImportError:
        print("FAIL metewright package not importable; run from the repo root with the venv active")
        return 1

    tmp = tempfile.mkdtemp()
    db = str(Path(tmp) / "mw.db")
    cfg_path = Path(tmp) / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "seats": [],
                "retention": {"max_observation_age_days": 30, "health_days": 5, "rollup_days": 20},
            }
        )
    )

    store = ObservationStore(db)

    def seed(sig_type, days_old, facts=None, unit=None, window=None):
        obs = base_observation(
            {"provider": "testp", "account": "a1", "seat": "s1"},
            {"type": sig_type, "unit": unit, "window": window, "facts": facts or {}},
            "probe",
            "test",
        )
        obs["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
        obs["idempotency_key"] = f"validate-retention/{uuid.uuid4()}"
        store.ingest(obs)

    seed("collector_health", 10, {"status": "ok"})
    seed("collector_health", 10, {"status": "ok"})
    seed("quota_usage", 40, {"used": 50, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"})
    seed("quota_usage", 40, {"used": 60, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"})
    seed("quota_usage", 1, {"used": 70, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"})
    seed("collector_health", 1, {"status": "ok"})
    prefix = store.table_prefix
    observations_table = f"{prefix}observations"
    rollups_table = f"{prefix}observation_rollups"
    store.close()

    mw = [sys.executable, "-m", "metewright.cli"]

    # Case 2 first (negative): --dry-run reports eligibility but changes nothing.
    dry = subprocess.run(
        mw + ["prune", "--db", db, "--config", str(cfg_path), "--dry-run"],
        capture_output=True,
        text=True,
    )
    dry_out = json.loads(dry.stdout) if dry.returncode == 0 else {}
    conn = sqlite3.connect(db)
    rows_after_dry = conn.execute(f"SELECT COUNT(*) AS n FROM {observations_table}").fetchone()[0]
    conn.close()
    check(
        "negative: --dry-run reports eligible rows but deletes nothing",
        dry_out.get("health_rows_eligible") == 2
        and dry_out.get("observations_eligible") == 2
        and dry_out.get("rollup_groups") == 1
        and rows_after_dry == 6,
        f"eligible={dry_out.get('observations_eligible')} rows={rows_after_dry}",
    )

    # Case 1 (positive): real prune removes old health, rolls up old quota, keeps recent.
    real = subprocess.run(
        mw + ["prune", "--db", db, "--config", str(cfg_path)],
        capture_output=True,
        text=True,
    )
    out = json.loads(real.stdout) if real.returncode == 0 else {}
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    remaining = conn.execute(f"SELECT COUNT(*) AS n FROM {observations_table}").fetchone()["n"]
    rollups = conn.execute(f"SELECT * FROM {rollups_table}").fetchall()
    check(
        "positive: old health rows pruned, old quota rolled up, recent rows intact",
        real.returncode == 0
        and out.get("health_deleted") == 2
        and out.get("observations_deleted") == 2
        and out.get("rollups_written") == 1
        and len(rollups) == 1
        and rollups[0]["min_used"] == 50
        and rollups[0]["max_used"] == 60
        and rollups[0]["observation_count"] == 2
        and remaining == 3,
        f"deleted={out.get('observations_deleted')} rollups={len(rollups)} remaining={remaining}",
    )

    # Case 3 (positive): prune_run audit observation is journaled.
    audit = conn.execute(
        f"SELECT COUNT(*) AS n FROM {observations_table} WHERE json_extract(payload, '$.signal.type') = 'prune_run'"
    ).fetchone()["n"]
    check("positive: prune_run audit observation is journaled", audit == 1 and out.get("audit") == "journaled")

    # Case 4 (negative): append-only trigger restored — direct DELETE must abort.
    try:
        conn.execute(f"DELETE FROM {observations_table}")
        conn.commit()
        intact = False
    except sqlite3.IntegrityError:
        intact = True
    conn.close()
    check("negative: observations append-only trigger restored after prune", intact)

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} retention validation case(s) failed")
        return 1
    print("PASS: all retention validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
