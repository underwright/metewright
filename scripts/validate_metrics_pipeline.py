#!/usr/bin/env python3
"""Validate the live success-metrics pipeline (gh-159).

Positive: served decisions are journaled with freshness verdicts, journaled
quota_forecast predictions are paired with observed exhaustion, allocations and
consumption reports feed replay, and `metewright metrics --db` / `GET /v1/metrics`
report measured values. Negative: unobservable or unproven metrics stay
`unmeasurable` (censored / no-data), never fabricated zeros.

Requirements: the dev checkout venv (`.venv/bin/metewright`) or an installed
`metewright` console script on PATH. No network, no fixtures directory.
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

from metewright.metrics import evaluate_forecasts  # noqa: E402


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    raise RuntimeError("metewright console script is not installed")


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
        return exc.code, json.loads(exc.read().decode("utf-8"))


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(provider, account, seat, observed_at, used, limit, reset_at, suffix, stale_minutes=60):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-mp-{suffix}",
        "idempotency_key": f"metrics-pipeline/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "metrics-pipeline-validation"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=stale_minutes)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def forecast_observation(provider, account, seat, observed_at, projected_exhaustion_at, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-mp-{suffix}",
        "idempotency_key": f"metrics-pipeline/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "inferred", "source": "forecast"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=6)),
        "signal": {
            "type": "quota_forecast",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {
                "status": "ok",
                "confidence": "medium",
                "projected_exhaustion_at": iso(projected_exhaustion_at),
            },
        },
    }


def run_metrics(db_path):
    result = subprocess.run(
        [*cli_command(), "metrics", "--db", str(db_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"metrics --db failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)

    # --- negative: empty store reports unmeasurable, never zeros ---------------
    with tempfile.TemporaryDirectory() as tmp:
        metrics = run_metrics(Path(tmp) / "empty.db")
        empty_ok = all(
            metrics["metrics"][name]["status"] == "unmeasurable" and metrics["metrics"][name]["value"] is None
            for name in (
                "forecast_accuracy",
                "decision_freshness",
                "reset_window_utilization",
                "allocation_calibration",
            )
        )
        failures += not report(
            "negative: empty store reports every metric unmeasurable with no fabricated zeros",
            empty_ok,
            json.dumps({name: metrics["metrics"][name]["status"] for name in metrics["metrics"]}),
        )

    # --- unit-level: evaluate_forecasts outcome labeling -----------------------
    evals = evaluate_forecasts(
        [
            forecast_observation("claude", "work", "primary", now - timedelta(hours=2), now + timedelta(hours=2), "f1"),
            forecast_observation(
                "claude", "work", "secondary", now - timedelta(hours=2), now - timedelta(hours=2), "f2"
            ),
            quota_observation(
                "claude",
                "work",
                "primary",
                now - timedelta(minutes=30),
                100,
                100,
                now + timedelta(hours=10),
                "q-exhaust",
            ),
        ],
        iso(now),
    )
    outcomes = {item["identity"]["seat"]: item["outcome"] for item in evals}
    failures += not report(
        "positive: journaled forecasts pair into observed + false_alarm evaluations",
        outcomes.get("primary") == "observed" and outcomes.get("secondary") == "false_alarm" and len(evals) == 2,
        json.dumps(outcomes),
    )

    pending = evaluate_forecasts(
        [forecast_observation("claude", "work", "primary", now, now + timedelta(minutes=30), "f3")],
        iso(now),
    )
    failures += not report(
        "negative: prediction inside its tolerance window stays censored, not observed",
        len(pending) == 1 and pending[0]["outcome"] == "censored" and pending[0].get("observed_at") is None,
        json.dumps(pending),
    )

    wrong_window = evaluate_forecasts(
        [
            forecast_observation("claude", "work", "primary", now - timedelta(hours=2), now + timedelta(hours=2), "f4"),
            {
                **quota_observation(
                    "claude",
                    "work",
                    "primary",
                    now - timedelta(minutes=30),
                    100,
                    100,
                    now + timedelta(hours=10),
                    "q-other-window",
                ),
                "signal": {
                    "type": "quota_usage",
                    "unit": "tokens",
                    "window": {"kind": "daily", "duration": "P1D"},
                    "facts": {"used": 100, "limit": 100, "reset_at": iso(now + timedelta(hours=10))},
                },
            },
        ],
        iso(now),
    )
    failures += not report(
        "negative: exhaustion in a different window does not satisfy the prediction",
        len(wrong_window) == 1 and wrong_window[0]["outcome"] == "censored",
        json.dumps(wrong_window),
    )

    # --- unit-level: emit-on-change dedup ---------------------------------------
    from metewright.forecast import emit_forecast_observations
    from metewright.store import open_store

    with tempfile.TemporaryDirectory() as tmp:
        store = open_store(db_path=Path(tmp) / "emit.db")
        series = [
            quota_observation(
                "claude", "work", "primary", now - timedelta(minutes=m), u, 100, now + timedelta(hours=10), f"e{m}"
            )
            for m, u in ((40, 10), (30, 20), (20, 30), (10, 40))
        ]
        for obs in series:
            store.ingest(obs)
        first = emit_forecast_observations(store, now)
        second = emit_forecast_observations(store, now)
        failures += not report(
            "positive: forecast emit-on-change journals once then dedups",
            first >= 1 and second == 0,
            f"first={first} second={second}",
        )
        store.close()

    # --- end-to-end: served decisions + live metrics over HTTP -----------------
    config = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "claude", "account": "work", "seat": "primary"}],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "metrics.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(db_path),
                "--config",
                str(tmp_path / "config.json"),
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
            # Deadline-based readiness: the fixed 50-iteration loop this replaces
            # gave the service only ~5s to start — not enough on a loaded host
            # (observed intermittent FAIL locally) — and it stopped retrying after
            # any non-200 response instead of only on success.
            started = False
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    break
                try:
                    # /v1/probes is not a journaled decision endpoint — safe for
                    # readiness polling without skewing the event count.
                    code, _ = request_json(base + "/v1/probes")
                    if code == 200:
                        started = True
                        break
                except (OSError, json.JSONDecodeError):
                    pass
                time.sleep(0.2)
            failures += not report("positive: service starts for live pipeline run", started)
            if started:
                for index, used in enumerate((10, 20, 30, 40)):
                    code, _ = request_json(
                        base + "/v1/observations",
                        "POST",
                        quota_observation(
                            "claude",
                            "work",
                            "primary",
                            now - timedelta(minutes=30 - index * 5),
                            used,
                            100,
                            now + timedelta(hours=10),
                            f"q{index}",
                        ),
                    )
                    if code not in (200, 201):
                        break
                code, _ = request_json(
                    base + "/v1/observations",
                    "POST",
                    forecast_observation(
                        "claude", "work", "primary", now - timedelta(minutes=3), now - timedelta(minutes=1), "f-live"
                    ),
                )
                failures += not report(
                    "positive: fixture + forecast observations ingest", code in (200, 201), str(code)
                )

                preflight_request = {
                    "schema_version": "metewright.preflight-request.v1",
                    "mode": "strict",
                    "demand": {
                        "schema_version": "metewright.demand.v1",
                        "demand_id": "metrics-pipeline",
                        "idempotency_key": "metrics-pipeline-1",
                        "consumer": "metrics-pipeline",
                        "issued_at": iso(now),
                        "requirements": {"effort": {"unit": "requests", "amount": 1}},
                    },
                    "candidates": [{"provider": "claude", "account": "work", "seat": "primary"}],
                }
                served = [
                    request_json(base + "/v1/status"),
                    request_json(base + "/v1/availability?provider=claude&seat=primary&account=work"),
                    request_json(base + "/v1/forecast"),
                    request_json(base + "/v1/pick", "POST", {}),
                    request_json(base + "/v1/preflight", "POST", preflight_request),
                ]
                failures += not report(
                    "positive: decision endpoints all return 200",
                    all(code == 200 for code, _ in served),
                    json.dumps([code for code, _ in served]),
                )

                # Exhaustion observed after the forecast's observed_at pairs the
                # prediction as `observed` at ~zero error (post-decision so the
                # seat is still pickable above).
                code, _ = request_json(
                    base + "/v1/observations",
                    "POST",
                    quota_observation(
                        "claude",
                        "work",
                        "primary",
                        now - timedelta(minutes=1),
                        100,
                        100,
                        now + timedelta(hours=10),
                        "q-exhausted",
                    ),
                )

                metrics_doc = run_metrics(db_path)
                facts = metrics_doc["facts"]
                metrics = metrics_doc["metrics"]
                failures += not report(
                    "positive: metrics --db reads live decision events and evaluates journaled forecast",
                    facts["decision_event_count"] == 5
                    and metrics["decision_freshness"]["status"] == "measured"
                    and metrics["decision_freshness"]["value"] == 1.0
                    and metrics["forecast_accuracy"]["status"] == "measured"
                    and metrics["forecast_accuracy"]["value"] == 1.0,
                    json.dumps(
                        {
                            "events": facts["decision_event_count"],
                            "freshness": metrics["decision_freshness"].get("value"),
                            "accuracy": metrics["forecast_accuracy"].get("value"),
                        }
                    ),
                )

                code, body = request_json(base + "/v1/metrics")
                failures += not report(
                    "positive: GET /v1/metrics serves the same live document",
                    code == 200
                    and body.get("schema_version") == "metewright.metrics.v1"
                    and body["facts"]["decision_event_count"] >= 5
                    and body["metrics"]["decision_freshness"]["status"] == "measured",
                    f"code={code}",
                )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    return failures


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
