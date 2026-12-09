#!/usr/bin/env python3
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.ingest import ingest_validated  # noqa: E402
from metewright.probes import base_observation  # noqa: E402
from metewright.store import SqliteStore  # noqa: E402

IDENTITY = {"provider": "claude", "account": "work", "seat": "primary"}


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


def quota_signal(duration: str, limit_kind: str, used: float) -> dict:
    return {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": duration},
        "facts": {"used": used, "limit": 100, "limit_kind": limit_kind, "reset_at": "2026-12-05T12:00:00Z"},
    }


def main() -> None:
    db = ROOT / "build" / "validate-history.db"
    db.parent.mkdir(exist_ok=True)
    if db.exists():
        db.unlink()

    options = {**IDENTITY, "observed_at": "2026-12-05T10:00:00Z", "stale_seconds": 900}
    store = SqliteStore(db)
    try:
        first = base_observation(options, quota_signal("PT5H", "session", 40), "probe", "history-validator")
        second = base_observation(options, quota_signal("P7D", "weekly_all", 90), "probe", "history-validator")
        repeat = base_observation(options, quota_signal("PT5H", "session", 40), "probe", "history-validator")
        for observation in (first, second, repeat):
            outcome = ingest_validated(store, observation)
            ok("seed capture persisted", outcome["accepted"], str(outcome))
        ok(
            "repeated capture with same source timestamp gets a distinct idempotency key",
            first["idempotency_key"] != repeat["idempotency_key"],
        )
    finally:
        store.close()

    r = run("history", "--db", str(db), "--provider", "claude", "--seat", "primary")
    ok("history exits 0", r.returncode == 0, r.stderr.strip())
    doc = json.loads(r.stdout)
    ok("history schema", doc["schema_version"] == "metewright.history.v1")
    ok("history keeps every capture", doc["count"] == 3, f"count={doc['count']}")
    ok(
        "history labels each window",
        {row["window_label"] for row in doc["readings"]} == {"PT5H/session", "P7D/weekly_all"},
        str({row["window_label"] for row in doc["readings"]}),
    )
    ok(
        "history exposes capture and source timestamps",
        all(row["captured_at"] and row["observed_at"] for row in doc["readings"]),
    )
    ok(
        "repeated reading is retained as its own row",
        len([row for row in doc["readings"] if row["window_label"] == "PT5H/session"]) == 2,
    )

    empty = run("history", "--db", str(db), "--since", "2099-01-01T00:00:00Z")
    ok("negative: since filter excludes all readings", empty.returncode == 0 and json.loads(empty.stdout)["count"] == 0)

    bad = run("history", "--db", str(db), "--since", "not-a-time")
    ok("negative: invalid since is rejected", bad.returncode != 0 and "FAIL history" in bad.stderr)

    print("All quota history validation checks passed.")


if __name__ == "__main__":
    main()
