#!/usr/bin/env python3
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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
    for field in ["seat", "state", "quota", "reset_at", "freshness"]:
        ok(f"seat row has {field}", field in seat)

    # Positive: human-readable output
    r2 = run("quotas", "--db", str(db), "--config", str(config), "--no-collect")
    ok("human quotas exits 0", r2.returncode == 0, r2.stderr.strip())
    ok("human output shows header", "Metewright quotas @" in r2.stdout)
    ok("human output shows STATE", "STATE" in r2.stdout)

    # Negative: collect without configured probes fails clearly
    bad_cfg = ROOT / "build" / "empty-config.json"
    bad_cfg.write_text('{"schema_version":"metewright.config.v1","seats":[]}', encoding="utf-8")
    r3 = run("quotas", "--db", str(db), "--config", str(bad_cfg))
    ok("missing probes fails", r3.returncode != 0)
    ok("missing probes error is clear", "no configured probes" in r3.stderr.lower())

    print("All quota MVP validation checks passed.")


if __name__ == "__main__":
    main()
