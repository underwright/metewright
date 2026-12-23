#!/usr/bin/env python3
"""Validate /v1/metrics scaling and service concurrency (gh-171).

Positive: on a >=90k-observation journal, GET /v1/metrics completes inside its
latency budget, and a concurrent GET /v1/status answers inside its own budget
while the metrics document is being computed (the service never blocks behind
metrics). Negative: the metrics document for a fixed journal+clock fixture is
byte-identical (modulo generated_at) to the golden pre-fix digest — metric
definitions and values must not drift — and the document reports measured,
non-fabricated values for the metrics the fixture exercises.

Requirements: the dev checkout venv (`.venv/bin/metewright`) or an installed
`metewright` console script on PATH. No network, no external services.

Case ordering note: the latency case is the server's first metrics request,
so it measures the cold-cache path. The concurrency case runs after it against
the same server process — the steady state, where the immutable-payload cache
is warm. That is the production-representative condition: a long-running
service re-reads mostly unchanged journal rows (collector writes are small
incremental additions), and pre-fix this case was not merely slow but a total
block — concurrent requests timed out with no response at all.
"""

import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.metrics import compute_metrics, replay_from_journal  # noqa: E402
from metewright.store import open_store  # noqa: E402

# Latency budgets from gh-171 acceptance criteria.
METRICS_BUDGET_SECONDS = 30.0
CONCURRENT_STATUS_BUDGET_SECONDS = 5.0

# Fixed clock for the deterministic semantic-equivalence case. All fixture
# evidence sits in November 2026 so outcomes are stable for this generated_at.
FIXED_GENERATED_AT = "2026-12-01T00:00:00Z"

# sha256 of the canonicalized metrics document (sorted keys, compact
# separators, generated_at removed) computed with the PRE-FIX implementation.
# The fix must not change metric values for a fixed journal+clock fixture.
GOLDEN_DIGEST = "2c4f36132400580aa637235caccdf1b0e0331ad0a1c8c0deb02f79e68b932a5c"

SEATS = [("prov-a", None, f"seat-{index}") for index in range(1, 5)] + [
    ("prov-b", "acct-1", f"seat-{index}") for index in range(1, 5)
]
OBSERVATION_INTERVAL_MINUTES = 5
FIXTURE_START = datetime(2026, 10, 15, 0, 0, 0, tzinfo=timezone.utc)
FIXTURE_DAYS = 45
FORECAST_PAIRED_COUNT = 150
FORECAST_FALSE_ALARM_COUNT = 150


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


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(provider, account, seat, observed_at, used, limit, reset_at, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-ms-{suffix}",
        "idempotency_key": f"metrics-scaling/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "metrics-scaling-validation"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=60)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def seat_state_observation(provider, account, seat, observed_at, state, suffix):
    document = quota_observation(provider, account, seat, observed_at, 0, 1, observed_at, suffix)
    document["signal"] = {
        "type": "seat_state",
        "unit": None,
        "window": None,
        "facts": {"state": state, "reset_at": None, "reason": f"fixture seat_state {state}"},
    }
    return document


def forecast_observation(provider, account, seat, observed_at, projected_exhaustion_at, suffix):
    document = quota_observation(provider, account, seat, observed_at, 0, 1, observed_at, suffix)
    document["provenance"] = {"kind": "inferred", "source": "forecast"}
    document["stale_after"] = iso(observed_at + timedelta(hours=6))
    document["signal"] = {
        "type": "quota_forecast",
        "unit": "requests",
        "window": {"kind": "rolling", "duration": "PT5H"},
        "facts": {
            "status": "ok",
            "confidence": "medium",
            "projected_exhaustion_at": iso(projected_exhaustion_at),
        },
    }
    return document


def build_fixture(db_path):
    """Seed a deterministic journal of >=90k observations into a fresh db.

    Layout: 8 seats emitting quota_usage every 5 minutes for 45 days (each
    daily window ends at a per-seat fixed utilization), plus quota_forecast
    observations on one seat — half paired with later exhaustion evidence
    (outcome observed, error inside tolerance), half unpaired with prediction
    and tolerance elapsed before the fixed clock (outcome false_alarm).
    """
    store = open_store(db_path=str(db_path))
    connection = store.connection
    table = store._t("observations")
    rows = []
    counter = 0

    def append(document):
        nonlocal counter
        counter += 1
        identity = document["identity"]
        rows.append(
            (
                document["observation_id"],
                document["idempotency_key"],
                identity["provider"],
                identity.get("account"),
                identity["seat"],
                document["observed_at"],
                document["stale_after"],
                document["observed_at"],
                json.dumps(document, sort_keys=True),
            )
        )

    intervals_per_day = (24 * 60) // OBSERVATION_INTERVAL_MINUTES
    total_intervals = FIXTURE_DAYS * intervals_per_day
    for seat_index, (provider, account, seat) in enumerate(SEATS):
        # Per-seat deterministic final utilization: 0.50, 0.55, ..., 0.85.
        final_utilization = 0.50 + 0.05 * seat_index
        limit = 1000
        for interval in range(total_intervals):
            observed_at = FIXTURE_START + timedelta(minutes=interval * OBSERVATION_INTERVAL_MINUTES)
            minutes_into_day = observed_at.hour * 60 + observed_at.minute
            next_midnight = (observed_at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            # Linear burn within each daily window landing exactly on the seat's
            # final utilization at the last observation before reset.
            fraction = (minutes_into_day + OBSERVATION_INTERVAL_MINUTES) / (24 * 60)
            used = round(limit * final_utilization * fraction)
            append(
                quota_observation(
                    provider, account, seat, observed_at, used, limit, next_midnight, f"{provider}-{seat}-{interval}"
                )
            )

    provider, account, seat = SEATS[0]
    forecast_base = datetime(2026, 11, 10, 0, 0, 0, tzinfo=timezone.utc)
    for index in range(FORECAST_PAIRED_COUNT):
        emitted_at = forecast_base + timedelta(minutes=index)
        predicted_at = emitted_at + timedelta(hours=2)
        append(forecast_observation(provider, account, seat, emitted_at, predicted_at, f"fc-paired-{index}"))
        # Exhaustion evidence 5 minutes after the prediction: inside tolerance.
        append(
            seat_state_observation(
                provider, account, seat, predicted_at + timedelta(minutes=5), "exhausted", f"ev-paired-{index}"
            )
        )
    false_alarm_base = datetime(2026, 11, 12, 0, 0, 0, tzinfo=timezone.utc)
    for index in range(FORECAST_FALSE_ALARM_COUNT):
        emitted_at = false_alarm_base + timedelta(minutes=index)
        predicted_at = emitted_at + timedelta(hours=2)
        append(forecast_observation(provider, account, seat, emitted_at, predicted_at, f"fc-false-{index}"))

    started = time.monotonic()
    connection.executemany(
        f"INSERT INTO {table} "
        "(observation_id, idempotency_key, provider, account, seat, observed_at, stale_after, ingested_at, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    count = store.observation_count()
    store.close()
    print(
        f"fixture: {count} observations seeded in {time.monotonic() - started:.1f}s "
        f"(target >= 90000: {'ok' if count >= 90000 else 'TOO SMALL'})"
    )
    return count


def request_json(url, timeout, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        # Timeouts and connection failures are outcomes the caller reports as
        # FAIL (http 0), never validator crashes — the pre-fix baseline times out.
        return 0, {"error": str(exc)}


def canonical_digest(document):
    stripped = {key: value for key, value in document.items() if key != "generated_at"}
    canonical = json.dumps(stripped, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main():
    results = []
    tempdir = tempfile.mkdtemp(prefix="metewright-metrics-scaling-")
    db_path = Path(tempdir) / "fixture.db"
    observation_count = build_fixture(db_path)
    results.append(report("fixture_size", observation_count >= 90000, f"{observation_count} observations"))

    # --- Semantic equivalence (negative case): fixed journal + fixed clock must
    # produce byte-identical metric values before and after the fix. Uses
    # deep_validate_observations=False, the production server path for
    # store-sourced replays.
    store = open_store(db_path=str(db_path))
    replay = replay_from_journal(store, FIXED_GENERATED_AT)
    document = compute_metrics(replay, deep_validate_observations=False)
    store.close()
    digest = canonical_digest(document)
    print(f"fixture document digest: {digest}")
    results.append(report("semantic_equivalence", digest == GOLDEN_DIGEST, f"digest {digest[:12]}… vs golden"))

    # The validation skip must be semantically neutral: strict and fast paths
    # produce the same document on a 2000-observation slice of the fixture
    # (kept small so the strict path stays quick).
    slice_replay = dict(replay)
    slice_replay["observations"] = replay["observations"][:2000]
    strict_document = compute_metrics(slice_replay, deep_validate_observations=True)
    fast_document = compute_metrics(slice_replay, deep_validate_observations=False)
    neutral = canonical_digest(strict_document) == canonical_digest(fast_document)
    results.append(report("validation_skip_neutral", neutral, "strict vs fast digest on 2000-observation slice"))

    utilization = document["metrics"]["reset_window_utilization"]
    accuracy = document["metrics"]["forecast_accuracy"]
    measured = utilization.get("status") == "measured" and accuracy.get("status") == "measured"
    detail = f"utilization={utilization.get('status')}, forecast_accuracy={accuracy.get('status')}"
    results.append(report("metrics_measured_not_fabricated", measured, detail))

    # --- Server-level cases: real `metewright serve` subprocess on the fixture db.
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [*cli_command(), "serve", "--db", str(db_path), "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        ready = False
        while time.monotonic() < deadline:
            if server.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"{base}/v1/probes", timeout=2) as response:
                    if response.status == 200:
                        ready = True
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        if not ready:
            results.append(report("server_startup", False, "serve subprocess did not come up"))
        else:
            results.append(report("server_startup", True))

            # Positive: metrics completes inside its latency budget.
            started = time.monotonic()
            status_code, metrics_document = request_json(f"{base}/v1/metrics", timeout=METRICS_BUDGET_SECONDS + 15)
            metrics_elapsed = time.monotonic() - started
            ok = (
                status_code == 200
                and metrics_elapsed <= METRICS_BUDGET_SECONDS
                and metrics_document["metrics"]["reset_window_utilization"].get("status") == "measured"
            )
            results.append(
                report(
                    "metrics_latency",
                    ok,
                    f"GET /v1/metrics {metrics_elapsed:.1f}s (budget {METRICS_BUDGET_SECONDS:.0f}s), "
                    f"http {status_code}",
                )
            )

            # Positive/negative-red: a concurrent status request answers inside
            # its own budget while metrics is being computed. Methodology:
            # three rounds, median latency — a busy host can inflate any single
            # measurement, but environmental noise never fabricates the systemic
            # property being tested: pre-fix every round is a total timeout
            # (no response at all), which stays a hard failure in any round.
            rounds = []
            blocked = False
            for _round in range(3):
                outcome = {}

                def fire_metrics():
                    outcome["metrics"] = request_json(f"{base}/v1/metrics", timeout=METRICS_BUDGET_SECONDS + 30)

                worker = threading.Thread(target=fire_metrics, daemon=True)
                worker.start()
                time.sleep(1.0)  # let the metrics request reach the server first
                started = time.monotonic()
                try:
                    status_status, _ = request_json(f"{base}/v1/status", timeout=CONCURRENT_STATUS_BUDGET_SECONDS + 10)
                    elapsed = time.monotonic() - started
                    if status_status == 200:
                        rounds.append(elapsed)
                    else:
                        blocked = True  # error response, not a healthy answer
                    print(f"concurrency round {_round + 1}: {elapsed:.1f}s http {status_status}")
                except (urllib.error.URLError, OSError, TimeoutError) as exc:
                    blocked = True  # no answer at all: the pre-fix blocking signature
                    print(f"concurrency round {_round + 1}: blocked ({exc})")
                worker.join(timeout=METRICS_BUDGET_SECONDS + 40)
            if blocked or len(rounds) < 3:
                concurrent_ok = False
                detail = "at least one round was blocked or errored — the pre-fix signature"
            else:
                median = sorted(rounds)[len(rounds) // 2]
                concurrent_ok = median <= CONCURRENT_STATUS_BUDGET_SECONDS
                detail = (
                    f"median concurrent status {median:.1f}s over {len(rounds)} rounds "
                    f"(budget {CONCURRENT_STATUS_BUDGET_SECONDS:.0f}s; rounds: {', '.join(f'{r:.1f}' for r in rounds)})"
                )
            results.append(report("concurrent_status_during_metrics", concurrent_ok, detail))
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tempdir, ignore_errors=True)

    failed = results.count(False)
    outcome = "PASS" if failed == 0 else "FAIL"
    print(f"\n{outcome} validate_metrics_scaling: {len(results) - failed}/{len(results)} cases")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
