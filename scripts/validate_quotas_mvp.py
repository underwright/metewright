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


def seed_multi_window(db: Path) -> None:
    store = SqliteStore(db)
    try:
        options = {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observed_at": "2026-12-05T10:00:00Z",
            "stale_seconds": 3600,
        }
        for duration, limit_kind, used in [("PT5H", "session", 40), ("P7D", "weekly_all", 90)]:
            obs = base_observation(
                options,
                {
                    "type": "quota_usage",
                    "unit": "percent",
                    "window": {"kind": "rolling", "duration": duration},
                    "facts": {
                        "used": used,
                        "limit": 100,
                        "limit_kind": limit_kind,
                        "reset_at": "2026-12-05T12:00:00Z",
                    },
                },
                "probe",
                "quota-validator",
            )
            result = ingest_validated(store, obs)
            ok(f"seed {limit_kind} accepted", result["accepted"], str(result))
    finally:
        store.close()


def main() -> None:
    db = ROOT / "build" / "validate-quotas.db"
    db.parent.mkdir(exist_ok=True)
    if db.exists():
        db.unlink()
    config = ROOT / "examples" / "config" / "ai-subscriptions.json"

    # Positive: no-collect displays quota summary from config/journal
    r = run("quotas", "--db", str(db), "--config", str(config), "--no-collect", "--json")
    ok("quotas --no-collect exits 0", r.returncode == 0, r.stderr.strip() or r.stdout[-200:])
    doc = json.loads(r.stdout)
    ok("quotas document has schema", doc["quotas"]["schema_version"] == "metewright.quotas.v1")
    ok("quotas lists seats", len(doc["quotas"]["seats"]) >= 1)
    seat = doc["quotas"]["seats"][0]
    for field in ["seat", "state", "quota", "reset_at", "freshness", "window"]:
        ok(f"seat row has {field}", field in seat)
    ok("no-quota row shows fallback window", seat["window"] == "-", str(seat))

    # Positive: human-readable output
    r2 = run("quotas", "--db", str(db), "--config", str(config), "--no-collect")
    ok("human quotas exits 0", r2.returncode == 0, r2.stderr.strip())
    ok("human output shows header", "Metewright quotas @" in r2.stdout)
    ok("human output shows STATE", "STATE" in r2.stdout)
    ok("human output shows WINDOW", "WINDOW" in r2.stdout)

    # Positive: multi-window quota rows are all shown (not collapsed to first)
    seed_multi_window(db)
    r_multi = run("quotas", "--db", str(db), "--config", str(config), "--no-collect", "--json")
    ok("multi-window quotas exits 0", r_multi.returncode == 0, r_multi.stderr.strip())
    multi = json.loads(r_multi.stdout)
    rows = [row for row in multi["quotas"]["seats"] if row["seat"] == "claude/work/primary"]
    windows = {row["window"] for row in rows}
    ok("multi-window shows session window", "PT5H/session" in windows, str(windows))
    ok("multi-window shows weekly_all window", "P7D/weekly_all" in windows, str(windows))
    ok("multi-window does not collapse to one row", len(rows) >= 2, str(rows))

    # Negative: collect without configured probes fails clearly
    bad_cfg = ROOT / "build" / "empty-config.json"
    bad_cfg.write_text('{"schema_version":"metewright.config.v1","seats":[]}', encoding="utf-8")
    r3 = run("quotas", "--db", str(db), "--config", str(bad_cfg))
    ok("missing probes fails", r3.returncode != 0)
    ok("missing probes error is clear", "no configured probes" in r3.stderr.lower())

    print("All quota MVP validation checks passed.")


if __name__ == "__main__":
    main()
