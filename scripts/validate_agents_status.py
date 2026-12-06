#!/usr/bin/env python3
"""Validate the Underwright-facing required-agent status contract.

Positive: a fresh `harness@node` mapped to a provider/account/seat with multiple
quota windows is ready and launchable, and every window is returned.

Negative: missing, stale, exhausted, and malformed required lists are explicit
and never launchable; --strict exits non-zero.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def run(*args: str) -> subprocess.CompletedProcess[str]:
    py = ROOT / ".venv" / "bin" / "python"
    exe = str(py) if py.exists() else sys.executable
    return subprocess.run([exe, "-m", "metewright", *args], cwd=ROOT, text=True, capture_output=True)


def quota(duration: str, limit_kind: str, used: float, reset_at: str) -> dict:
    return {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": duration},
        "facts": {"used": used, "limit": 100, "limit_kind": limit_kind, "reset_at": reset_at},
    }


def seed(store, identity: dict, *signals: dict, observed_at: str, stale_after: str) -> None:
    options = {**identity, "observed_at": observed_at, "stale_after": stale_after}
    for signal in signals:
        outcome = ingest_validated(store, base_observation(options, signal, "probe", "agents-status-validator"))
        ok("seed observation persisted", outcome["accepted"], str(outcome))


def main() -> None:
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    db = build / "validate-agents-status.db"
    if db.exists():
        db.unlink()
    required_file = build / "validate-agents-required.json"
    invalid_file = build / "validate-agents-invalid.json"

    now = datetime.now(UTC)
    fresh_at = iso(now - timedelta(seconds=60))
    fresh_until = iso(now + timedelta(minutes=10))
    stale_at = iso(now - timedelta(hours=1))
    stale_until = iso(now - timedelta(minutes=30))
    reset_at = iso(now + timedelta(hours=2))

    store = SqliteStore(db)
    try:
        seed(
            store,
            {"provider": "codex", "account": "work", "seat": "primary"},
            quota("PT5H", "session", 40, reset_at),
            quota("P7D", "weekly_all", 60, reset_at),
            observed_at=fresh_at,
            stale_after=fresh_until,
        )
        seed(
            store,
            {"provider": "claude", "account": "work", "seat": "stale"},
            quota("PT5H", "session", 10, reset_at),
            observed_at=stale_at,
            stale_after=stale_until,
        )
        seed(
            store,
            {"provider": "grok", "account": "work", "seat": "exhausted"},
            quota("PT5H", "session", 100, reset_at),
            observed_at=fresh_at,
            stale_after=fresh_until,
        )
    finally:
        store.close()

    required_file.write_text(
        json.dumps(
            {
                "required": [
                    {
                        "agent_id": "codex@dev-eastus2",
                        "node": "dev-eastus2",
                        "harness": "codex",
                        "provider": "codex",
                        "account": "work",
                        "seat": "primary",
                    },
                    {
                        "agent_id": "claude@dev-eastus2",
                        "node": "dev-eastus2",
                        "harness": "claude",
                        "provider": "claude",
                        "account": "work",
                        "seat": "stale",
                    },
                    {
                        "agent_id": "grok@dev-eastus2",
                        "node": "dev-eastus2",
                        "harness": "grok",
                        "provider": "grok",
                        "account": "work",
                        "seat": "exhausted",
                    },
                    {
                        "agent_id": "missing@dev-eastus2",
                        "node": "dev-eastus2",
                        "harness": "missing",
                        "provider": "missing",
                        "account": "work",
                        "seat": "primary",
                    },
                ]
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    result = run("agents-status", "--db", str(db), "--required-file", str(required_file), "--json")
    ok("agents-status exits 0 for a valid required list", result.returncode == 0, result.stderr.strip())
    document = json.loads(result.stdout)
    ok("schema is metewright.agents-status.v1", document["schema_version"] == "metewright.agents-status.v1")
    ok("reports every required agent", len(document["agents"]) == 4, f"agents={len(document['agents'])}")
    rows = {row["agent_id"]: row for row in document["agents"]}

    codex = rows["codex@dev-eastus2"]
    ok("positive: fresh mapped agent is ready", codex["status"] == "ready", codex["status"])
    ok("positive: fresh mapped agent is launchable", codex["launchable"] is True)
    ok("positive: every quota window is returned", len(codex["quota_windows"]) == 2, str(codex["quota_windows"]))
    ok(
        "positive: windows are labelled",
        {window["window_label"] for window in codex["quota_windows"]} == {"session", "weekly_all"},
    )
    ok("positive: freshness is explicit", codex["freshness"]["fresh"] is True)

    stale = rows["claude@dev-eastus2"]
    ok("negative: stale evidence is not ready", stale["status"] == "stale", stale["status"])
    ok("negative: stale evidence is not launchable", stale["launchable"] is False)
    ok("negative: stale reason is explicit", "no_fresh_evidence" in stale["reasons"], str(stale["reasons"]))

    exhausted = rows["grok@dev-eastus2"]
    ok("negative: exhausted quota blocks launch", exhausted["status"] == "exhausted", exhausted["status"])
    ok("negative: exhausted agent is not launchable", exhausted["launchable"] is False)
    ok("negative: exhausted reset is reported", exhausted["reset_at"] == reset_at, str(exhausted["reset_at"]))

    missing = rows["missing@dev-eastus2"]
    ok("negative: missing agent is reported, not omitted", missing["status"] == "missing", missing["status"])
    ok("negative: missing agent is not launchable", missing["launchable"] is False)

    strict = run("agents-status", "--db", str(db), "--required-file", str(required_file), "--strict")
    ok(
        "negative: --strict fails when a required agent is not launchable",
        strict.returncode == 2,
        str(strict.returncode),
    )

    invalid_file.write_text(json.dumps({"required": [{"node": "n"}]}) + "\n", encoding="utf-8")
    invalid = run("agents-status", "--db", str(db), "--required-file", str(invalid_file))
    ok(
        "negative: malformed required list is rejected",
        invalid.returncode != 0 and "FAIL agents-status" in invalid.stderr,
        invalid.stderr.strip(),
    )

    print("All agents-status validation checks passed.")


if __name__ == "__main__":
    main()
