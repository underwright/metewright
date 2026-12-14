#!/usr/bin/env python3
"""Post-deploy validator for the grok dual-quota collect (billing API + `grok usage`).

The grok seat has two independent quota surfaces: the weekly credit pool from
`GET cli-chat-proxy.grok.com/v1/billing?format=credits` and the monthly plan
limit that only `grok usage` prints (the Anysphere daemon-backed surface).
GrokUsageProbe merges both into one seat state.

positive — recorded API + CLI fixtures produce two quota_usage windows
  (credit_pool and monthly_plan/pro) and an `available` seat_state;
negative — a 100% monthly-limit CLI fixture drives the seat `exhausted`
  even while the credit pool is nearly full, and a blank CLI surface still
  yields the API-only window.

Run: python scripts/validate_grok_dual_quota.py
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args):
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=60, check=False)


def journal(db):
    result = run("journal", "--db", str(db))
    return json.loads(result.stdout) if result.returncode == 0 else []


def signals(db, signal_type):
    return [e["observation"] for e in journal(db) if e["observation"]["signal"]["type"] == signal_type]


def collect(db, *extra):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        "grok-usage-probe",
        "--provider",
        "grok",
        "--account",
        "default",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "grok-build-cli",
        *extra,
    )


def window_kinds(db):
    return {
        o["signal"]["facts"].get("limit_kind"): o["signal"]["facts"]
        for o in signals(db, "quota_usage")
    }


def seat_state(db):
    states = signals(db, "seat_state")
    return states[-1]["signal"]["facts"]["state"] if states else None


API_FIXTURE = {
    "config": {
        "creditUsagePercent": 4.0,
        "currentPeriod": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "start": "2026-12-07T16:46:38Z",
            "end": "2026-12-14T16:46:38Z",
        },
    }
}


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        api = tmp / "api.json"
        api.write_text(json.dumps(API_FIXTURE), encoding="utf-8")
        cli_ok = tmp / "usage-ok.txt"
        cli_ok.write_text("Plan: Pro\nMonthly limit: 30%\nNext reset: January 6, 08:00\n", encoding="utf-8")

        db = tmp / "merged.db"
        result = collect(
            db,
            "--grok-usage-probe-api-recorded-response",
            str(api),
            "--grok-usage-probe-cli-recorded-response",
            str(cli_ok),
        )
        kinds = window_kinds(db)
        failures += not report(
            "positive: api + cli fixtures emit both quota windows and available seat",
            result.returncode == 0
            and kinds.get("credit_pool", {}).get("used") == 4.0
            and kinds.get("monthly_plan/pro", {}).get("used") == 30.0
            and seat_state(db) == "available",
            result.stderr + result.stdout[:200],
        )

        cli_full = tmp / "usage-full.txt"
        cli_full.write_text(
            "Plan: Pro\nMonthly limit: 100%\nNext reset: January 6, 08:00\n",
            encoding="utf-8",
        )
        db = tmp / "exhausted.db"
        result = collect(
            db,
            "--grok-usage-probe-api-recorded-response",
            str(api),
            "--grok-usage-probe-cli-recorded-response",
            str(cli_full),
        )
        states = signals(db, "seat_state")
        facts = states[-1]["signal"]["facts"] if states else {}
        failures += not report(
            "negative: 100% monthly plan exhausts seat despite 4% credit pool",
            seat_state(db) == "exhausted" and facts.get("reset_at") is not None,
            result.stderr + result.stdout[:200],
        )

        cli_blank = tmp / "usage-blank.txt"
        cli_blank.write_text("not the usage format\n", encoding="utf-8")
        db = tmp / "api-only.db"
        result = collect(
            db,
            "--grok-usage-probe-api-recorded-response",
            str(api),
            "--grok-usage-probe-cli-recorded-response",
            str(cli_blank),
        )
        kinds = window_kinds(db)
        failures += not report(
            "negative: unparseable cli output still yields the api credit-pool window",
            result.returncode == 0
            and list(kinds) == ["credit_pool"]
            and seat_state(db) == "available",
            result.stderr + result.stdout[:200],
        )

    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURES'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
