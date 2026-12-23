#!/usr/bin/env python3
"""Post-deploy validator for metewright burn-rate forecasting (gh-63).

Cases:
  1. positive: two observations 24h apart (20% -> 60%) project exhaustion
     ~1.0 day out at a 40pt/day burn rate.
  2. negative: a single observation degrades to insufficient_history.
  3. negative: a window reset mid-series (60% -> 5%) projects only from the
     post-reset segment — no backwards/negative exhaustion.
  4. positive: `metewright forecast --emit` journals a quota_forecast
     observation that validates against the observation schema.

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

    from metewright.forecast import compute_forecast
    from metewright.security import sanitize_observation
    from metewright.validation import validate_observation

    def quota(days_ago, used, reset="2026-12-15T00:00:00Z"):
        obs = base_observation(
            {"provider": "p", "account": "a", "seat": "s"},
            {
                "type": "quota_usage",
                "unit": "percent",
                "window": {"kind": "weekly", "duration": "P7D"},
                "facts": {"used": used, "limit": 100, "reset_at": reset},
            },
            "probe",
            "validate-forecast",
        )
        obs["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        return obs

    # 1. positive: 20% -> 60% over 24h = 40pt/day; 40pt remaining => ~1.0 day.
    result = compute_forecast([quota(1, 20), quota(0, 60)])
    check(
        "positive: burn rate and exhaustion projected from a 2-point series",
        result["status"] == "ok"
        and abs(result["burn_rate_pct_per_day"] - 40.0) < 0.5
        and abs(result["days_to_exhaustion"] - 1.0) < 0.1
        and result["projected_exhaustion_at"],
        f"rate={result.get('burn_rate_pct_per_day')} days={result.get('days_to_exhaustion')}",
    )

    # 2. negative: single observation -> insufficient_history.
    result = compute_forecast([quota(0, 60)])
    check(
        "negative: single observation reports insufficient_history",
        result["status"] == "insufficient_history",
    )

    # 3. negative: reset mid-series — only the post-reset segment drives the projection.
    result = compute_forecast(
        [
            quota(3, 40),
            quota(2, 60),
            quota(1, 5, reset="2026-12-08T00:00:00Z"),
            quota(0, 15, reset="2026-12-08T00:00:00Z"),
        ]
    )
    check(
        "negative: window reset projects only from the post-reset segment",
        result["status"] == "ok"
        and abs(result["burn_rate_pct_per_day"] - 10.0) < 0.5
        and result["days_to_exhaustion"] is not None
        and result["days_to_exhaustion"] > 0
        and abs(result["days_to_exhaustion"] - 8.5) < 0.2,
        f"rate={result.get('burn_rate_pct_per_day')} days={result.get('days_to_exhaustion')}",
    )

    # 4. positive: forecast --emit journals a validating quota_forecast observation.
    tmp = tempfile.mkdtemp()
    db = str(Path(tmp) / "mw.db")
    store = ObservationStore(db)
    for obs in (quota(1, 20), quota(0, 60)):
        obs["idempotency_key"] = f"validate-forecast/{uuid.uuid4()}"
        store.ingest(obs)
    store.close()
    cfg_path = Path(tmp) / "config.json"
    cfg_path.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}))
    proc = subprocess.run(
        [sys.executable, "-m", "metewright.cli", "forecast", "--db", db, "--config", str(cfg_path), "--emit"],
        capture_output=True,
        text=True,
    )
    emitted = json.loads(proc.stdout) if proc.returncode == 0 else []
    conn = sqlite3.connect(db)
    obs_table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name LIKE '%observations' AND name NOT LIKE '%rollup%'"
        " ORDER BY name LIMIT 1"
    ).fetchone()
    journaled = (
        conn.execute(
            f"SELECT payload FROM {obs_table[0]} WHERE json_extract(payload, '$.signal.type') = 'quota_forecast'"
        ).fetchall()
        if obs_table
        else []
    )
    conn.close()
    journaled_valid = journaled and not validate_observation(sanitize_observation(json.loads(journaled[0][0])))
    check(
        "positive: forecast --emit journals a schema-valid quota_forecast observation",
        proc.returncode == 0 and len(emitted) == 1 and emitted[0]["status"] == "ok" and journaled_valid,
        f"emitted={len(emitted)} journaled={len(journaled)}",
    )

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} forecast validation case(s) failed")
        return 1
    print("PASS: all forecast validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
