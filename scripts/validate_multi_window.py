#!/usr/bin/env python3
"""Validator for gh-109: a seat summary must surface every fresh quota
window's reset, not collapse N windows to one iteration-order-dependent
`reset_at`.

Seeds a store with two fresh `quota_usage` windows for one seat (session
resetting sooner, weekly resetting later — both `available`), then checks
`metewright status`:

- positive: the seat row carries a `windows` list containing BOTH resets,
  and the legacy seat-level `reset_at` is deterministic — the earliest
  upcoming reset (the session window).
- determinism: a second store seeded in reverse order yields the same
  seat `reset_at` and the same `windows` content.
- stale drop: a stale window is flagged `fresh: false` in `windows`
  (surfaced but not fresh evidence).

On main before the fix, the positive case fails (no `windows` key)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.ingest import ingest_validated  # noqa: E402
from metewright.probes import base_observation  # noqa: E402
from metewright.store import SqliteStore  # noqa: E402

FAILURES: list[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    status = "PASS" if cond else "FAIL"
    msg = f"{status} {name}"
    if detail:
        msg += f" - {detail}"
    print(msg)
    if not cond:
        FAILURES.append(name)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def run(*args: str) -> subprocess.CompletedProcess[str]:
    py = ROOT / ".venv" / "bin" / "python"
    exe = str(py) if py.exists() else sys.executable
    return subprocess.run([exe, "-m", "metewright", *args], cwd=ROOT, text=True, capture_output=True)


def window_observation(now: datetime, limit_kind: str, used: int, reset_in_hours: int, order: int):
    session = limit_kind == "session"
    kind = "rolling" if session else limit_kind if limit_kind in {"weekly", "monthly", "daily"} else "weekly"
    signal = {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": kind, "duration": "PT5H" if session else "P7D"},
        "facts": {
            "used": used,
            "limit": 100,
            "limit_kind": limit_kind,
            "group": "claude",
            "reset_at": iso(now + timedelta(hours=reset_in_hours)),
        },
    }
    return base_observation(
        {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observed_at": iso(now),
            "stale_after": iso(now + timedelta(hours=1)),
            "capture_nonce": f"multi-window-{limit_kind}-{order}",
        },
        signal,
        "probe",
        "quota-validator",
    )


def seed(db: Path, now: datetime, reverse: bool = False) -> dict:
    """Seed session(+2h) and weekly(+48h) windows; return expected resets."""
    resets = {"session": iso(now + timedelta(hours=2)), "weekly_all": iso(now + timedelta(hours=48))}
    kinds = ["session", "weekly_all"]
    if reverse:
        kinds.reverse()
    store = SqliteStore(db)
    try:
        for order, limit_kind in enumerate(kinds):
            reset_in = 2 if limit_kind == "session" else 48
            obs = window_observation(now, limit_kind, used=40, reset_in_hours=reset_in, order=order)
            result = ingest_validated(store, obs)
            ok(f"seed {limit_kind} accepted (reverse={reverse})", result["accepted"], str(result))
    finally:
        store.close()
    return resets


def seat_row(db: Path, config: Path) -> dict:
    r = run("status", "--db", str(db), "--config", str(config))
    ok("status exits 0", r.returncode == 0, r.stderr.strip() or r.stdout[-200:])
    doc = json.loads(r.stdout)
    seats = [s for s in doc["seats"] if s["identity"] == {"provider": "claude", "account": "work", "seat": "primary"}]
    ok("claude/work/primary seat present", len(seats) == 1, json.dumps(doc["seats"])[:200])
    return seats[0]


def main() -> None:
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    config = ROOT / "examples" / "config" / "ai-subscriptions.json"
    now = datetime.now(timezone.utc).replace(microsecond=0)

    db = build / "validate-multi-window.db"
    if db.exists():
        db.unlink()
    resets = seed(db, now)
    seat = seat_row(db, config)

    # Positive: every fresh quota window's reset is surfaced, none dropped.
    windows = seat.get("windows")
    ok(
        "seat row exposes windows list",
        isinstance(windows, list) and len(windows) == 2,
        f"windows={json.dumps(windows)[:300] if windows is not None else 'ABSENT'}",
    )
    if isinstance(windows, list):
        seen = {w.get("limit_kind") or w.get("window_label"): w.get("reset_at") for w in windows}
        for kind, expected in resets.items():
            ok(
                f"window {kind} reset surfaced",
                any(
                    (w.get("facts") or {}).get("limit_kind") == kind and w.get("reset_at") == expected for w in windows
                ),
                f"seen={seen}",
            )

    # Seat-level reset_at: deterministic — earliest upcoming fresh reset.
    ok(
        "seat reset_at is earliest upcoming (session)",
        seat.get("reset_at") == resets["session"],
        f"reset_at={seat.get('reset_at')} expected={resets['session']}",
    )

    # Determinism: reversed insert order → identical verdict.
    db2 = build / "validate-multi-window-rev.db"
    if db2.exists():
        db2.unlink()
    seed(db2, now, reverse=True)
    seat2 = seat_row(db2, config)
    ok(
        "reversed insert order gives same seat reset_at",
        seat2.get("reset_at") == seat.get("reset_at"),
        f"fwd={seat.get('reset_at')} rev={seat2.get('reset_at')}",
    )
    if isinstance(windows, list) and isinstance(seat2.get("windows"), list):
        fwd = sorted(json.dumps(w, sort_keys=True) for w in windows)
        rev = sorted(json.dumps(w, sort_keys=True) for w in seat2["windows"])
        ok("reversed insert order gives same windows", fwd == rev)

    # Stale windows surface but are flagged not-fresh.
    stale_now = now
    db3 = build / "validate-multi-window-stale.db"
    if db3.exists():
        db3.unlink()
    store = SqliteStore(db3)
    try:
        stale_obs = window_observation(stale_now - timedelta(hours=3), "monthly", used=10, reset_in_hours=400, order=9)
        result = ingest_validated(store, stale_obs)
        ok("seed stale monthly accepted", result["accepted"], str(result))
        fresh_obs = window_observation(stale_now, "session", used=40, reset_in_hours=2, order=10)
        result = ingest_validated(store, fresh_obs)
        ok("seed fresh session accepted", result["accepted"], str(result))
    finally:
        store.close()
    seat3 = seat_row(db3, config)
    wins3 = seat3.get("windows") or []
    monthly = [w for w in wins3 if (w.get("facts") or {}).get("limit_kind") == "monthly"]
    session = [w for w in wins3 if (w.get("facts") or {}).get("limit_kind") == "session"]
    ok("stale window still surfaced", len(monthly) == 1, f"windows={json.dumps(wins3)[:200]}")
    if monthly:
        ok("stale window flagged fresh=false", monthly[0].get("fresh") is False)
    if session:
        ok("fresh window flagged fresh=true", session[0].get("fresh") is True)

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED")
        sys.exit(1)
    print("\nAll multi-window checks passed.")


if __name__ == "__main__":
    main()
