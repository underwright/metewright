#!/usr/bin/env python3
"""Validate the cost_budget capacity class (gh-155): metered dollar caps as capacity.

Requirements: run from the repository root with `jsonschema` installed; the
server and CLI are invoked with `sys.executable -m metewright` from this
checkout. Fixtures: a temporary config + SQLite journal under a
TemporaryDirectory, served by `metewright serve` on a free loopback port;
teardown terminates the server and removes the directory. No shared state.

Cases (PASS/FAIL per line, non-zero exit on any FAIL):
  positive  cost_budget with headroom derives available; pick selects it for a fitting usd estimated_cost
  positive  spent near cap derives constrained
  positive  forecast reports projected_budget_exhaustion (time-to-cap) from a spend series
  positive  Cursor Team Admin spend collection emits schema-valid cost_budget capacity
  positive  `metewright attest-budget` (manual attestation collector) is accepted
  negative  spent == cap derives exhausted and pick excludes it
  negative  remaining budget < estimated_cost is excluded (estimated_cost_exceeds_remaining_capacity)
  negative  unknown spend (spent=null) stays unknown, never coerced to available
  negative  a negative cap is rejected by the observation contract
  negative  no spend-tracking surface (invoice / per-task billing) is exposed
"""

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.probes import CursorUsageProbe  # noqa: E402
from metewright.validation import validate_observation  # noqa: E402

PROVIDER = "openai-api"
SEATS = ["key-headroom", "key-near-cap", "key-at-cap", "key-unknown", "key-mixed", "key-capped-mixed"]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail and not ok else ''}")
    return ok


def cli_command():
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


def percent_quota(seat, observed_at, used, limit, reset_at, suffix):
    document = budget(seat, observed_at, None, None, reset_at, f"quota-{suffix}")
    document["signal"] = {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": "PT5H"},
        "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
    }
    return document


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
            cwd=ROOT,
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
                percent_quota("key-mixed", now - timedelta(minutes=1), 10.0, 100.0, period_end, "1"),
                budget("key-mixed", now - timedelta(minutes=2), 30.0, 50.0, period_end, "1"),
                percent_quota("key-capped-mixed", now, 10.0, 100.0, period_end, "1"),
                budget("key-capped-mixed", now - timedelta(minutes=1), 50.0, 50.0, period_end, "1"),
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
                "negative: an older at-cap budget still gates a newer available percent quota",
                availability(base, "key-capped-mixed") == "exhausted",
                availability(base, "key-capped-mixed"),
            )
            failures += not report(
                "negative: unknown spend stays unknown",
                availability(base, "key-unknown") == "unknown",
                availability(base, "key-unknown"),
            )

            code, availability_doc = request_json(
                f"{base}/v1/availability?provider={PROVIDER}&account=fleet&seat=key-headroom"
            )
            snapshot_schema = json.loads((ROOT / "schemas" / "snapshot.schema.json").read_text(encoding="utf-8"))
            snapshot_errors = []
            if code == 200:
                validator = Draft202012Validator(snapshot_schema, format_checker=FormatChecker())
                snapshot_errors = list(validator.iter_errors(availability_doc.get("snapshot") or {}))
            budget_window = None
            if code == 200:
                for window in (availability_doc.get("snapshot") or {}).get("windows", []):
                    if window.get("signal_type") == "cost_budget":
                        budget_window = window
            failures += not report(
                "positive: cost_budget snapshot is schema-valid with a normalized budget window",
                code == 200
                and not snapshot_errors
                and budget_window is not None
                and budget_window.get("unit") == "usd"
                and budget_window.get("remaining") == 34.0,
                [str(error.message) for error in snapshot_errors[:3]] or json.dumps(availability_doc)[:400],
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
            mixed = next((c for c in pick.get("candidates", []) if c["identity"]["seat"] == "key-mixed"), None)
            failures += not report(
                "positive: mixed percent-quota/usd-budget seat prices work against the budget reading",
                mixed is not None
                and mixed["facts"]["remaining_capacity"] == 20.0
                and mixed["facts"]["capacity_signal"] == "cost_budget"
                and mixed["facts"]["capacity_unit"] == "usd",
                json.dumps(mixed),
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

            code, lease_pick = request_json(
                base + "/v1/pick",
                "POST",
                {
                    "requirements": {"model_tier": "heavy"},
                    "estimated_cost": {"amount": 10.0, "unit": "USD"},
                    "lease": {"ttl_seconds": 120, "harness": "cost-budget-validation"},
                },
            )
            allocation_id = (lease_pick.get("lease") or {}).get("allocation_id") if code == 200 else None
            failures += not report(
                "positive: lease can reserve metered budget capacity",
                code == 200
                and allocation_id
                and (lease_pick.get("lease") or {}).get("status") == "active"
                and lease_pick.get("candidates", [{}])[0].get("identity", {}).get("seat") == "key-headroom",
                json.dumps(lease_pick)[:500],
            )
            code, after_lease = request_json(
                base + "/v1/pick",
                "POST",
                {"requirements": {"model_tier": "heavy"}, "estimated_cost": {"amount": 25.0, "unit": "usd"}},
            )
            after_excluded = {e["identity"]["seat"]: e["reasons"] for e in after_lease.get("excluded", [])}
            failures += not report(
                "negative: quantified lease reservations subtract from remaining budget across USD case",
                "estimated_cost_exceeds_remaining_capacity" in after_excluded.get("key-headroom", []),
                json.dumps(after_lease)[:600],
            )
            if allocation_id:
                request_json(base + f"/v1/allocations/{allocation_id}/release", "POST", {})

            code, forecast = request_json(base + "/v1/forecast?horizon=21d")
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
            timeline_events = {(e.get("event"), e.get("type")) for e in (seat_fc or {}).get("timeline", [])}
            failures += not report(
                "positive: forecast distinguishes budget reset/exhaustion timeline events",
                ("budget_period_reset", "fact") in timeline_events
                and ("projected_budget_exhaustion", "inference") in timeline_events,
                json.dumps((seat_fc or {}).get("timeline", [])),
            )

            code, series_doc = request_json(base + f"/v1/seats/{PROVIDER}/key-headroom/series?account=fleet")
            budget_series = []
            if code == 200:
                budget_series = [
                    item for item in series_doc.get("series", []) if item.get("window_label") == "budget usd"
                ]
            points = budget_series[0].get("points", []) if budget_series else []
            failures += not report(
                "positive: series API normalizes cost_budget spend as used/limit capacity",
                code == 200
                and len(budget_series) == 1
                and budget_series[0].get("signal_type") == "cost_budget"
                and budget_series[0].get("unit") == "usd"
                and [point.get("used") for point in points] == [10.0, 12.0, 14.0, 16.0]
                and points[-1].get("limit") == 50.0
                and points[-1].get("remaining") == 34.0,
                json.dumps(series_doc)[:500],
            )

            code, history_doc = request_json(base + "/v1/history?type=cost_budget")
            history_rows = []
            if code == 200:
                history_rows = [
                    row
                    for row in history_doc.get("readings", [])
                    if row.get("identity", {}).get("seat") == "key-headroom"
                ]
            failures += not report(
                "positive: history API normalizes cost_budget spend as used/limit capacity",
                code == 200
                and len(history_rows) == 4
                and [row.get("used") for row in history_rows] == [10.0, 12.0, 14.0, 16.0]
                and history_rows[-1].get("limit") == 50.0
                and history_rows[-1].get("unit") == "usd",
                json.dumps(history_doc)[:500],
            )

            code, quotas_doc = request_json(base + "/v1/quotas")
            budget_rows = []
            if code == 200:
                budget_rows = [
                    row
                    for row in quotas_doc.get("seats", [])
                    if row.get("signal_type") == "cost_budget" and row.get("seat") == f"{PROVIDER}/fleet/key-headroom"
                ]
            failures += not report(
                "positive: quotas surface lists metered budget headroom as capacity",
                code == 200
                and len(budget_rows) == 1
                and budget_rows[0].get("type") == "quota"
                and budget_rows[0].get("window") == "budget usd"
                and "34 left" in budget_rows[0].get("quota", "")
                and budget_rows[0].get("signal_state") == "available",
                json.dumps(quotas_doc)[:500],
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

        cursor_payload = tmp_path / "cursor-team-spend.json"
        cursor_payload.write_text(
            json.dumps(
                {
                    "teamMemberSpend": [
                        {"email": "seat@example.test", "overallSpendCents": 2450.0, "effectivePerUserLimitDollars": 100}
                    ]
                }
            ),
            encoding="utf-8",
        )
        cursor_result = CursorUsageProbe().collect(
            {
                "provider": "cursor",
                "account": "fleet",
                "seat": "cursor-primary",
                "timeout": 5,
                "cursor_usage_probe_api_recorded_response": str(cursor_payload),
            }
        )
        cursor_budgets = [o for o in cursor_result.observations if o["signal"]["type"] == "cost_budget"]
        cursor_errors = validate_observation(cursor_budgets[0]) if cursor_budgets else ["no cost_budget observation"]
        cursor_facts = cursor_budgets[0]["signal"]["facts"] if cursor_budgets else {}
        failures += not report(
            "positive: Cursor team-spend collector emits schema-valid cost_budget capacity",
            cursor_result.status == "ok"
            and len(cursor_budgets) == 1
            and not cursor_errors
            and cursor_facts.get("spent") == 24.5
            and cursor_facts.get("cap") == 100.0
            and cursor_facts.get("label") == "team_cycle_spend",
            f"errors={cursor_errors} observations={json.dumps(cursor_result.observations)[:500]}",
        )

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
            cwd=ROOT,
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
            cwd=ROOT,
        )
        failures += not report(
            "negative: attest-budget rejects a negative cap", attest_bad.returncode != 0, attest_bad.stdout
        )

    print(f"{'PASS' if failures == 0 else 'FAIL'} validate_cost_budget: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
