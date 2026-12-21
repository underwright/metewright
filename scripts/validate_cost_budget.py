#!/usr/bin/env python3
"""Validate the cost_budget capacity class (gh-155): metered dollar caps as capacity.

Requirements: the metewright package installed in the running interpreter's
environment (console script `metewright` beside `sys.executable` or on PATH)
plus `jsonschema`. Fixtures: a temporary config + SQLite journal under a
TemporaryDirectory, served by `metewright serve` on a free loopback port;
teardown terminates the server and removes the directory. No shared state.

Cases (PASS/FAIL per line, non-zero exit on any FAIL):
  positive  cost_budget with headroom derives available; pick selects it for a fitting usd estimated_cost
  positive  spent near cap derives constrained
  positive  forecast reports projected_budget_exhaustion (time-to-cap) from a spend series
  positive  `metewright attest-budget` (manual attestation collector) is accepted
  negative  spent == cap derives exhausted and pick excludes it
  negative  remaining budget < estimated_cost is excluded (estimated_cost_exceeds_remaining_capacity)
  negative  unknown spend (spent=null) stays unknown, never coerced to available
  negative  a negative cap is rejected by the observation contract
  negative  no spend-tracking surface (invoice / per-task billing) is exposed
"""

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROVIDER = "openai-api"
SEATS = ["key-headroom", "key-near-cap", "key-at-cap", "key-unknown"]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail and not ok else ''}")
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
            return response.status, json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def budget(seat, observed_at, spent, cap, reset_at, suffix, currency="USD"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-cost-budget-{seat}-{suffix}",
        "idempotency_key": f"cost-budget/{seat}/{suffix}",
        "identity": {
            "provider": PROVIDER,
            "account": "fleet",
            "seat": seat,
            "observer": {"node": "node-a", "harness": "billing-api"},
        },
        "provenance": {"kind": "probe", "source": "cost-budget-validation"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=2)),
        "signal": {
            "type": "cost_budget",
            "unit": "usd",
            "window": {"kind": "monthly", "duration": "P1M"},
            "facts": {"spent": spent, "cap": cap, "reset_at": iso(reset_at), "currency": currency},
        },
    }


def wait_for_server(base, server):
    for _ in range(100):
        if server.poll() is not None:
            return False
        try:
            code, _ = request_json(base + "/v1/status")
            return code == 200
        except (OSError, json.JSONDecodeError):
            time.sleep(0.1)
    return False


def availability(base, seat):
    code, body = request_json(f"{base}/v1/availability?provider={PROVIDER}&account=fleet&seat={seat}")
    if code != 200 or not isinstance(body, dict):
        return f"http-{code}:{body}"
    return ((body.get("snapshot") or {}).get("state") or {}).get("value")


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix="mw-cost-budget-") as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        db_path = tmp_path / "journal.db"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        {
                            "provider": PROVIDER,
                            "account": "fleet",
                            "seat": seat,
                            "capabilities": {"context_tokens": 200000, "model_tier": "heavy", "features": ["chat"]},
                        }
                        for seat in SEATS
                    ],
                }
            ),
            encoding="utf-8",
        )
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
            if not report("setup: metewright serve starts", wait_for_server(base, server)):
                return 1
            now = datetime.now(timezone.utc).replace(microsecond=0)
            period_end = now + timedelta(days=20)
            fixtures = [
                # headroom seat: $2/h burn from $10 -> $16 over 3h; cap $50 => ~17h to cap
                budget("key-headroom", now - timedelta(hours=3), 10.0, 50.0, period_end, "1"),
                budget("key-headroom", now - timedelta(hours=2), 12.0, 50.0, period_end, "2"),
                budget("key-headroom", now - timedelta(hours=1), 14.0, 50.0, period_end, "3"),
                budget("key-headroom", now, 16.0, 50.0, period_end, "4"),
                budget("key-near-cap", now, 47.0, 50.0, period_end, "1", currency="usd"),
                budget("key-at-cap", now, 50.0, 50.0, period_end, "1"),
                budget("key-unknown", now, None, 50.0, period_end, "1"),
            ]
            codes = [request_json(base + "/v1/observations", "POST", item)[0] for item in fixtures]
            failures += not report(
                "setup: cost_budget observations accepted by the contract",
                all(c in (200, 201) for c in codes),
                str(codes),
            )

            bad = budget("key-headroom", now, 1.0, -5.0, period_end, "bad")
            code, body = request_json(base + "/v1/observations", "POST", bad)
            failures += not report(
                "negative: negative cap rejected by observation contract", code >= 400, f"{code} {body}"
            )

            failures += not report(
                "positive: spent < cap with headroom derives available",
                availability(base, "key-headroom") == "available",
                availability(base, "key-headroom"),
            )
            failures += not report(
                "positive: spent near cap derives constrained",
                availability(base, "key-near-cap") == "constrained",
                availability(base, "key-near-cap"),
            )
            failures += not report(
                "negative: spent == cap derives exhausted",
                availability(base, "key-at-cap") == "exhausted",
                availability(base, "key-at-cap"),
            )
            failures += not report(
                "negative: unknown spend stays unknown",
                availability(base, "key-unknown") == "unknown",
                availability(base, "key-unknown"),
            )

            code, pick = request_json(
                base + "/v1/pick",
                "POST",
                {"requirements": {"model_tier": "heavy"}, "estimated_cost": {"amount": 5.0, "unit": "usd"}},
            )
            ranked = [c["identity"]["seat"] for c in pick.get("candidates", [])] if code == 200 else []
            excluded = {e["identity"]["seat"]: e["reasons"] for e in pick.get("excluded", [])} if code == 200 else {}
            top = pick["candidates"][0] if ranked else {}
            failures += not report(
                "positive: pick ranks the metered seat with budget headroom first",
                ranked[:1] == ["key-headroom"]
                and top["facts"]["remaining_capacity"] == 34.0
                and top["facts"]["capacity_signal"] == "cost_budget"
                and "cost_fit_sufficient" in top["inference"]["reasons"],
                json.dumps(pick)[:600],
            )
            failures += not report(
                "negative: pick excludes seat whose remaining budget < estimated_cost",
                "estimated_cost_exceeds_remaining_capacity" in excluded.get("key-near-cap", []),
                json.dumps(excluded),
            )
            failures += not report(
                "negative: pick excludes exhausted (spent == cap) seat",
                "state_exhausted" in excluded.get("key-at-cap", []),
                json.dumps(excluded),
            )
            unknown = next((c for c in pick.get("candidates", []) if c["identity"]["seat"] == "key-unknown"), None)
            failures += not report(
                "negative: unknown-spend seat is not credited budget (cost_fit unknown, ranked below headroom)",
                unknown is not None
                and unknown["facts"]["state"] == "unknown"
                and unknown["facts"]["remaining_capacity"] is None
                and "cost_fit_unknown" in unknown["inference"]["reasons"]
                and ranked.index("key-unknown") > ranked.index("key-headroom"),
                json.dumps(unknown),
            )
            code, pick_upper = request_json(
                base + "/v1/pick",
                "POST",
                {"requirements": {"model_tier": "heavy"}, "estimated_cost": {"amount": 40.0, "unit": "USD"}},
            )
            upper_excluded = {e["identity"]["seat"]: e["reasons"] for e in pick_upper.get("excluded", [])}
            failures += not report(
                "negative: cost above every headroom excludes the headroom seat (USD case-insensitive)",
                "estimated_cost_exceeds_remaining_capacity" in upper_excluded.get("key-headroom", []),
                json.dumps(upper_excluded),
            )

            code, forecast = request_json(base + "/v1/forecast?horizon=48h")
            seat_fc = None
            if code == 200:
                for item in forecast.get("seats", []):
                    if item.get("identity", {}).get("seat") == "key-headroom":
                        seat_fc = item
            events = [e for e in (seat_fc or {}).get("timeline", []) if e.get("event") == "projected_budget_exhaustion"]
            hours = None
            if events:
                at = datetime.fromisoformat(events[0]["at"].replace("Z", "+00:00"))
                hours = (at - now).total_seconds() / 3600
            failures += not report(
                "positive: forecast reports time-to-cap from spend observations (~17h at $2/h)",
                hours is not None and 15.5 <= hours <= 18.5,
                f"hours={hours} forecast={json.dumps(seat_fc)[:600]}",
            )

            for path in ("/v1/invoices", "/v1/billing/tasks", "/v1/spend"):
                code, _ = request_json(base + path)
                failures += not report(f"negative: no spend-tracking surface at {path}", code == 404, str(code))
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()

        attest = subprocess.run(
            [
                *cli_command(),
                "attest-budget",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
                "--provider",
                PROVIDER,
                "--account",
                "fleet",
                "--seat",
                "key-unknown",
                "--spent",
                "12.5",
                "--cap",
                "50",
                "--currency",
                "usd",
                "--reset-at",
                iso(period_end),
            ],
            capture_output=True,
            text=True,
        )
        ok = attest.returncode == 0 and json.loads(attest.stdout or "{}").get("accepted") is True
        failures += not report("positive: attest-budget manual attestation accepted", ok, attest.stdout + attest.stderr)
        attest_bad = subprocess.run(
            [
                *cli_command(),
                "attest-budget",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
                "--provider",
                PROVIDER,
                "--seat",
                "key-unknown",
                "--spent",
                "1",
                "--cap",
                "-1",
            ],
            capture_output=True,
            text=True,
        )
        failures += not report(
            "negative: attest-budget rejects a negative cap", attest_bad.returncode != 0, attest_bad.stdout
        )

    print(f"{'PASS' if failures == 0 else 'FAIL'} validate_cost_budget: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
