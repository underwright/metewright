#!/usr/bin/env python3
"""Validator for gh-110: read-side series/snapshots/history/seats endpoints.

Spins `metewright serve` on a temp store seeded with 2 seats x multiple quota
windows across 2+ days, plus a hand-inserted rollup row predating raw
retention. Asserts:

- positive: /v1/seats lists both identities with current state
- positive: /v1/seats/{p}/{s}/series returns one series per window with the
  seeded point counts, ordered by observed_at
- positive: from before raw retention returns rollup-sourced points
- positive: /v1/snapshots?at= reconstructs a past fleet state that differs
  from the current state
- positive: /v1/snapshots?from=&to= returns ordered instants
- positive: /v1/history filters by provider
- negative: unknown seat -> 404; malformed from -> 400; at+from -> 400

Prints PASS/FAIL per case; exits non-zero on any failure."""

import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(provider, account, seat, observed_at, used, limit, reset_at, limit_kind, window, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-series-{suffix}",
        "idempotency_key": f"series-validation/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "series-validation-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(days=10)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": window,
            "facts": {"used": used, "limit": limit, "limit_kind": limit_kind, "reset_at": iso(reset_at)},
        },
    }


def insert_rollup(db_path, provider, account, seat, day, last_used, limit, last_observed_at, window_kind="weekly"):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO metewright_observation_rollups (
                rollup_id, provider, account, seat, unit, window_kind, day,
                min_used, max_used, last_used, last_observed_at, limit_value,
                observation_count, rolled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"rollup-{provider}-{seat}-{day}-{window_kind}",
                provider,
                account,
                seat,
                "requests",
                window_kind,
                day,
                last_used - 5,
                last_used + 5,
                last_used,
                last_observed_at,
                limit,
                3,
                iso(datetime.now(timezone.utc)),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    session_window = {"kind": "rolling", "duration": "PT5H"}
    weekly_window = {"kind": "weekly", "duration": "P7D"}

    # Seat A: two windows, three readings each across two days.
    # Seat B: one window; was exhausted 2 days ago, available now — so a
    # snapshot at T-25h must reconstruct a different state than today.
    observations = []
    for i, age in enumerate([timedelta(days=2), timedelta(days=1), timedelta(hours=1)]):
        observations.append(
            quota_observation(
                "claude",
                "work",
                "primary",
                now - age,
                40 + i * 5,
                100,
                now + timedelta(hours=3),
                "session",
                session_window,
                f"a-session-{i}",
            )
        )
        observations.append(
            quota_observation(
                "claude",
                "work",
                "primary",
                now - age,
                55 + i * 5,
                100,
                now + timedelta(days=2),
                "weekly_all",
                weekly_window,
                f"a-weekly-{i}",
            )
        )
    observations.append(
        quota_observation(
            "codex",
            "default",
            "main",
            now - timedelta(days=2),
            100,
            100,
            now + timedelta(days=3),
            "weekly",
            weekly_window,
            "b-0",
        )
    )
    observations.append(
        quota_observation(
            "codex",
            "default",
            "main",
            now - timedelta(hours=1),
            10,
            100,
            now + timedelta(days=3),
            "weekly",
            weekly_window,
            "b-1",
        )
    )

    config = {
        "schema_version": "metewright.config.v1",
        "seats": [
            {"provider": "claude", "account": "work", "seat": "primary"},
            {"provider": "codex", "account": "default", "seat": "main"},
        ],
    }

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "api.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(150):
                if server.poll() is not None:
                    break
                try:
                    code, _ = request_json(base + "/v1/status")
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            failures += not report("positive: service starts for series validation", started)
            if not started:
                return 1

            ingest_ok = all(request_json(base + "/v1/observations", "POST", obs)[0] == 201 for obs in observations)
            failures += not report("positive: fixture observations ingested", ingest_ok)

            # Rollup row predating the raw retention window (10 days ago).
            old_day = (now - timedelta(days=10)).date().isoformat()
            insert_rollup(
                db_path,
                "claude",
                "work",
                "primary",
                old_day,
                80,
                100,
                iso(now - timedelta(days=10, hours=-1)),
            )

            seats = request_json(base + "/v1/seats")
            seats_ok = seats[0] == 200
            if seats_ok:
                body = seats[1]
                keys = {
                    (s["identity"]["provider"], s["identity"].get("account"), s["identity"]["seat"]): s["state"]
                    for s in body.get("seats", [])
                }
                seats_ok = (
                    body.get("schema_version") == "metewright.seats.v1"
                    and keys.get(("claude", "work", "primary")) == "available"
                    and keys.get(("codex", "default", "main")) == "available"
                )
            failures += not report(
                "positive: GET /v1/seats enumerates configured+observed identities", seats_ok, str(seats)
            )

            series = request_json(base + "/v1/seats/claude/primary/series?account=work")
            series_ok = series[0] == 200
            detail = str(series)
            if series_ok:
                body = series[1]
                by_key = {s["key"]: s for s in body.get("series", [])}
                session = by_key.get("session", {})
                weekly = by_key.get("weekly_all", {})
                times = [p["observed_at"] for p in session.get("points", [])]
                series_ok = (
                    body.get("schema_version") == "metewright.series.v1"
                    and session.get("point_count") == 3
                    and weekly.get("point_count") == 3
                    and session.get("source") == "journal"
                    and times == sorted(times)
                    and all(
                        {"observed_at", "used", "limit", "remaining", "reset_at", "state"} <= set(p)
                        for p in session.get("points", [])
                    )
                )
                detail = f"keys={sorted(by_key)} counts={[s.get('point_count') for s in body.get('series', [])]}"
            failures += not report("positive: GET series returns one ordered series per window", series_ok, detail)

            window_filter = request_json(base + "/v1/seats/claude/primary/series?account=work&window=weekly_all")
            failures += not report(
                "positive: window= filter narrows to one series",
                window_filter[0] == 200 and [s["key"] for s in window_filter[1].get("series", [])] == ["weekly_all"],
                str(window_filter),
            )

            long_from = iso(now - timedelta(days=30))
            long_series = request_json(
                base + f"/v1/seats/claude/primary/series?account=work&from={urllib.parse.quote(long_from)}"
            )
            rollup_ok = long_series[0] == 200
            if rollup_ok:
                sources = {s.get("source") for s in long_series[1].get("series", [])}
                rollup_ok = "rollup" in sources and "journal" in sources
            failures += not report(
                "positive: range spanning raw-retention boundary returns rollup points",
                rollup_ok,
                str(long_series)[:300],
            )

            past = iso(now - timedelta(days=1, hours=12))
            snap_at = request_json(base + f"/v1/snapshots?at={urllib.parse.quote(past)}")
            snap_ok = snap_at[0] == 200
            if snap_ok:
                states = {
                    (s["identity"]["provider"], s["identity"]["seat"]): s["state"] for s in snap_at[1].get("seats", [])
                }
                snap_ok = (
                    snap_at[1].get("schema_version") == "metewright.fleet-snapshot.v1"
                    and states.get(("codex", "main")) == "exhausted"
                    and states.get(("claude", "primary")) == "available"
                )
            failures += not report(
                "positive: /v1/snapshots?at= reconstructs a past state that differs from now",
                snap_ok,
                str(snap_at)[:300],
            )

            snap_range = request_json(
                base
                + "/v1/snapshots?from="
                + urllib.parse.quote(iso(now - timedelta(days=3)))
                + "&to="
                + urllib.parse.quote(iso(now))
            )
            range_ok = snap_range[0] == 200
            if range_ok:
                snaps = snap_range[1].get("snapshots", [])
                ats = [s["at"] for s in snaps]
                range_ok = len(snaps) >= 2 and ats == sorted(ats)
            failures += not report(
                "positive: /v1/snapshots?from=&to= returns ordered instants", range_ok, str(snap_range)[:200]
            )

            history = request_json(base + "/v1/history?provider=claude")
            history_ok = history[0] == 200
            if history_ok:
                body = history[1]
                history_ok = (
                    body.get("schema_version") == "metewright.history.v1"
                    and body.get("count") == 6
                    and all(r["identity"]["provider"] == "claude" for r in body.get("readings", []))
                )
            failures += not report("positive: /v1/history filters readings by provider", history_ok, str(history)[:300])

            missing = request_json(base + "/v1/seats/nope/nope/series")
            failures += not report(
                "negative: unknown seat series returns 404",
                missing[0] == 404 and missing[1].get("error") == "seat_not_found",
                str(missing),
            )

            bad_from = request_json(base + "/v1/seats/claude/primary/series?account=work&from=bogus")
            failures += not report(
                "negative: malformed from= returns 400 with error body",
                bad_from[0] == 400 and bad_from[1].get("error") == "invalid_time_range",
                str(bad_from),
            )

            bad_combo = request_json(
                base + "/v1/snapshots?at=" + urllib.parse.quote(past) + "&from=" + urllib.parse.quote(long_from)
            )
            failures += not report(
                "negative: at combined with from is rejected",
                bad_combo[0] == 400 and bad_combo[1].get("error") == "invalid_time_range",
                str(bad_combo),
            )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    if failures:
        print(f"FAIL: {failures} series API validation case(s) failed")
        return 1
    print("PASS: all series API validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
