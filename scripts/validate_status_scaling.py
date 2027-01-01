#!/usr/bin/env python3
"""Validate /v1/status scaling on production-shaped data (gh-172).

Positive: on a >=100k-observation production-shaped journal (>=15 multi-window
seats, mixed signal types), warm GET /v1/status completes inside its latency
budget, and a concurrent GET /v1/status answers inside its own budget while a
metrics document is being computed. Negative: the status document for a fixed
journal+clock fixture is byte-identical to the golden pre-change digest — the
derivation contract (state precedence, window/credit/topology/prediction
content, ordering) must not drift when the scan layer is consolidated.

Requirements: the dev checkout venv (`.venv/bin/metewright`) or an installed
`metewright` console script on PATH. No network, no external services.

Fixture shape note: row timestamps are fixed in October/November 2026 so the
golden digest is stable. At real validation time most rows are stale; that
does not materially change what this validator measures, because the cost
being validated is the per-row scan/annotation work the derive layer performs
on every row regardless of freshness (production rows are mostly fresh, which
adds only small post-scan derivation work). The digest case runs with the
process clocks patched to the fixed fixture clock, so it is deterministic
forever.

Latency methodology mirrors validate_metrics_scaling.py: budgets are medians
over rounds; a round that fails to answer at all is a hard failure regardless
of median. Dev-host load noise inflates timings; CI runners are authoritative.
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.store import open_store  # noqa: E402

# Latency budgets from gh-172 acceptance criteria.
STATUS_BUDGET_SECONDS = 1.5
CONCURRENT_STATUS_BUDGET_SECONDS = 5.0

# Fixed clock for the deterministic semantic-equivalence case. Fixture rows
# span the 45 days before this instant; the freshest rows are minutes old here.
FIXED_NOW = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)

# sha256 of the canonicalized status document (sorted keys, compact
# separators) at the fixed clock. Scan consolidation must not change the
# derived document for a fixed journal+clock fixture. Regenerated for gh-182,
# which deliberately adds a per-seat `disabled` field to the status document;
# stripping that field from the current document reproduces the previous
# golden (6f577e6e…) exactly, so no other derivation semantics moved.
# Regenerated again for gh-153, which deliberately adds per-seat `rate_limit`
# (and snapshot `rate_limits`) to the status document; stripping the
# rate_limit/rate_limits/rate_limited keys from that document reproduced the
# gh-182 golden (59889540…) exactly. Regenerated again for gh-156, which adds
# per-seat `concurrency`/`constraint`/`quota_state`; stripping those keys
# reproduces the gh-153 golden (ebd6ddd1…) exactly. gh-206 deliberately adds
# additive per-seat source-trust labels (`strict_evidence`/`degraded_sources`);
# canonicalization strips them because they do not alter derivation semantics
# and their contract is pinned by validate_source_trust.py.
GOLDEN_DIGEST = "8c6067f591a08d7e7b1cfc2c5650f4bab5000dbe0c1075b0d7ba241f8a1d7de8"

FIXTURE_START = datetime(2026, 10, 17, 0, 0, 0, tzinfo=timezone.utc)
OBSERVATION_INTERVAL_MINUTES = 5

# Per-seat row targets mirroring the production journal's skewed distribution
# (17 seats, ~112k rows total, a few hot seats and a long tail).
SEAT_ROW_TARGETS = [
    13287,
    12609,
    12592,
    10834,
    9875,
    8448,
    7580,
    7117,
    7103,
    7074,
    6045,
    3797,
    3787,
    1184,
    1001,
    186,
    186,
]


def seats():
    result = []
    for index in range(len(SEAT_ROW_TARGETS)):
        provider = ["prov-a", "prov-b", "prov-c"][index % 3]
        account = f"acct-{index % 2}" if provider != "prov-a" else None
        result.append((provider, account, f"seat-{index + 1}"))
    return result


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


def base_observation(provider, account, seat, observed_at, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-ss-{suffix}",
        "idempotency_key": f"status-scaling/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": f"node-{ord(suffix[-1]) % 3}", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "status-scaling-validation"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=60)),
        "signal": {},
    }


def quota_observation(provider, account, seat, observed_at, used, limit, reset_at, duration, kind, suffix):
    document = base_observation(provider, account, seat, observed_at, suffix)
    document["signal"] = {
        "type": "quota_usage",
        "unit": "requests",
        "window": {"kind": kind, "duration": duration},
        "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
    }
    return document


def seat_state_observation(provider, account, seat, observed_at, state, suffix):
    document = base_observation(provider, account, seat, observed_at, suffix)
    document["signal"] = {
        "type": "seat_state",
        "unit": None,
        "window": None,
        "facts": {"state": state, "reset_at": None, "reason": f"fixture seat_state {state}"},
    }
    return document


def failure_observation(provider, account, seat, observed_at, suffix):
    document = base_observation(provider, account, seat, observed_at, suffix)
    document["signal"] = {
        "type": "failure_observation",
        "unit": None,
        "window": None,
        "facts": {"class": "aborted_or_timeout", "redacted_excerpt": "fixture transient timeout", "reset_at": None},
    }
    return document


def health_observation(provider, account, seat, observed_at, suffix):
    document = base_observation(provider, account, seat, observed_at, suffix)
    document["signal"] = {
        "type": "collector_health",
        "unit": None,
        "window": None,
        "facts": {
            "cost_class": "non-generative",
            "detail": "fixture-probe",
            "duration_ms": 42,
            "error_class": None,
            "probe": "fixture-probe",
            "probe_version": "0.1.0",
            "status": "ok",
        },
    }
    return document


def build_fixture(db_path):
    """Seed a deterministic production-shaped journal into a fresh db.

    17 seats with the production journal's skewed per-seat row counts. Each
    seat emits two rolling quota windows (PT5H every tick, P7D every second
    tick), seat_state every fourth tick, collector_health every twentieth,
    and a failure_observation every fortieth — the production type mix.
    Burn is linear within each PT5H window landing on a per-seat utilization.
    """
    store = open_store(db_path=str(db_path))
    connection = store.connection
    table = store._t("observations")
    rows = []

    def append(document):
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

    for seat_index, ((provider, account, seat), target) in enumerate(zip(seats(), SEAT_ROW_TARGETS)):
        # Rows per tick ≈ 1 + 1/2 + 1/4 + 1/20 + 1/40 = 1.825; solve ticks for target.
        ticks = max(1, round(target / 1.825))
        # Anchor each seat's timeline so the last tick lands just before
        # FIXED_NOW: the freshest rows are minutes old at the fixture clock, so
        # the digest exercises real fresh-derivation paths (states, resets,
        # freshness) instead of a degenerate everything-stale document.
        end = FIXED_NOW - timedelta(minutes=10)
        final_utilization = 0.45 + 0.07 * (seat_index % 8)
        limit = 1000
        for tick in range(ticks):
            observed_at = end - timedelta(minutes=(ticks - 1 - tick) * OBSERVATION_INTERVAL_MINUTES)
            suffix = f"{seat_index}-{tick}"
            # PT5H window: linear burn within each 5h block.
            minutes_into_window = (observed_at.hour * 60 + observed_at.minute) % 300
            fraction = (minutes_into_window + OBSERVATION_INTERVAL_MINUTES) / 300
            window_start = observed_at - timedelta(minutes=minutes_into_window)
            append(
                quota_observation(
                    provider,
                    account,
                    seat,
                    observed_at,
                    round(limit * final_utilization * fraction),
                    limit,
                    window_start + timedelta(hours=5),
                    "PT5H",
                    "rolling",
                    f"{suffix}-q5",
                )
            )
            if tick % 2 == 0:
                # P7D window: slower linear burn over the week.
                minutes_into_week = (observed_at.weekday() * 24 + observed_at.hour) * 60 + observed_at.minute
                week_fraction = (minutes_into_week + 2 * OBSERVATION_INTERVAL_MINUTES) / (7 * 24 * 60)
                week_start = observed_at - timedelta(minutes=minutes_into_week)
                append(
                    quota_observation(
                        provider,
                        account,
                        seat,
                        observed_at,
                        round(8000 * 0.7 * week_fraction),
                        8000,
                        week_start + timedelta(days=7),
                        "P7D",
                        "rolling",
                        f"{suffix}-q7",
                    )
                )
            if tick % 4 == 0:
                state = ["available", "available", "available", "constrained"][seat_index % 4]
                append(seat_state_observation(provider, account, seat, observed_at, state, f"{suffix}-ss"))
            if tick % 20 == 0:
                append(health_observation(provider, account, seat, observed_at, f"{suffix}-ch"))
            if tick % 40 == 0:
                append(failure_observation(provider, account, seat, observed_at, f"{suffix}-fo"))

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
        f"(target >= 100000: {'ok' if count >= 100000 else 'TOO SMALL'})"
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
        # FAIL (http 0), never validator crashes.
        return 0, {"error": str(exc)}


def canonical_digest(document):
    # fleet.store.db_bytes reflects the host SQLite build's page layout, not
    # derivation semantics — strip it so the golden is portable across hosts.
    stripped = json.loads(json.dumps(document))
    stripped.get("fleet", {}).get("store", {}).pop("db_bytes", None)
    # gh-200 deliberately adds the canonical resource-pool surface. It is
    # additive to legacy seats and is pinned by validate_resource_identity.py;
    # this golden remains a regression check that the pre-existing derivation
    # contract did not move.
    stripped.get("fleet", {}).pop("resource_pool_count", None)
    stripped.pop("resource_pools", None)
    for seat in stripped.get("seats", []):
        seat.pop("strict_evidence", None)
        seat.pop("degraded_sources", None)
    canonical = json.dumps(stripped, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def status_document_at_fixed_clock(store):
    """status_document with every process clock pinned to FIXED_NOW.

    Patches the three clock sources the document path uses: the request clock
    in service (imported from derive), generated_at (imported from store),
    and derive's internal utc_now (used in the disagreement-collapse path).
    """
    from metewright import derive, service
    from metewright import store as store_module

    with (
        mock.patch.object(service, "utc_now_dt", return_value=FIXED_NOW),
        mock.patch.object(service, "utc_now", return_value=FIXED_NOW.isoformat().replace("+00:00", "Z")),
        mock.patch.object(derive, "utc_now", return_value=FIXED_NOW),
        mock.patch.object(store_module, "utc_now", return_value=FIXED_NOW.isoformat().replace("+00:00", "Z")),
    ):
        return service.status_document(store, {})


def main():
    results = []
    tempdir = tempfile.mkdtemp(prefix="metewright-status-scaling-")
    db_path = Path(tempdir) / "fixture.db"
    observation_count = build_fixture(db_path)
    seat_count = len(seats())
    sized = observation_count >= 100000 and seat_count >= 15
    results.append(report("fixture_size", sized, f"{observation_count} observations, {seat_count} multi-window seats"))

    # --- Semantic equivalence (negative case): fixed journal + fixed clock must
    # produce a byte-identical status document before and after scan
    # consolidation. Computed twice against the same store: the first pass
    # builds the incremental scan cache cold, the second exercises the
    # cache-hit serving path — both must reproduce the golden document.
    store = open_store(db_path=str(db_path))
    try:
        cold_document = status_document_at_fixed_clock(store)
        warm_document = status_document_at_fixed_clock(store)
    finally:
        store.close()
    digest = canonical_digest(cold_document)
    warm_digest = canonical_digest(warm_document)
    print(f"fixture document digest: {digest} (warm-path: {warm_digest})")
    equivalent = digest == GOLDEN_DIGEST and warm_digest == GOLDEN_DIGEST
    results.append(report("semantic_equivalence", equivalent, f"digest {digest[:12]}… vs golden, cold+warm paths"))

    # --- Server-level cases: real `metewright serve` subprocess on the fixture db.
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [*cli_command(), "serve", "--db", str(db_path), "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base}/v1/status", timeout=30) as response:
                    ready = response.status == 200
                    break
            except (urllib.error.URLError, OSError, TimeoutError):
                time.sleep(0.3)
        if not ready:
            results.append(report("server_ready", False, "server did not answer /v1/status within 30s"))
            print(f"\nFAIL validate_status_scaling: {sum(1 for ok in results if not ok)} case(s)")
            return 1

        # Warm status latency: first request warms the payload cache; the
        # budget applies to the median of the following warm rounds — the
        # production-representative steady state.
        request_json(f"{base}/v1/status", timeout=120)
        warm_times = []
        warm_ok = True
        for _ in range(3):
            started = time.monotonic()
            status, _payload = request_json(f"{base}/v1/status", timeout=30)
            elapsed = time.monotonic() - started
            if status != 200:
                warm_ok = False
            warm_times.append(elapsed)
        warm_times_sorted = sorted(warm_times)
        median_warm = warm_times_sorted[len(warm_times_sorted) // 2]
        rounds = ", ".join(f"{t:.1f}" for t in warm_times)
        latency_ok = warm_ok and median_warm <= STATUS_BUDGET_SECONDS
        results.append(
            report(
                "status_latency",
                latency_ok,
                f"median warm GET /v1/status {median_warm:.1f}s over 3 rounds "
                f"(budget {STATUS_BUDGET_SECONDS}s; rounds: {rounds})",
            )
        )

        # Concurrency: a status request issued while metrics is computing must
        # answer inside budget — extends the gh-171 acceptance to
        # production-shaped data. Median of 3 rounds; a round with no answer
        # is a hard fail regardless of median.
        concurrent_rounds = []
        concurrent_hard_fail = False
        for _ in range(3):
            outcome = {}

            def hit_metrics():
                outcome["metrics"] = request_json(f"{base}/v1/metrics", timeout=120)

            thread = threading.Thread(target=hit_metrics)
            thread.start()
            time.sleep(0.4)  # let the metrics request arrive first
            started = time.monotonic()
            status, _payload = request_json(f"{base}/v1/status", timeout=30)
            elapsed = time.monotonic() - started
            thread.join()
            if status != 200:
                concurrent_hard_fail = True
            concurrent_rounds.append((elapsed, status))
            print(f"concurrency round: {elapsed:.1f}s http {status}")
        times = sorted(elapsed for elapsed, _status in concurrent_rounds)
        median_concurrent = times[len(times) // 2]
        rounds = ", ".join(f"{elapsed:.1f}" for elapsed, _status in concurrent_rounds)
        concurrent_ok = not concurrent_hard_fail and median_concurrent <= CONCURRENT_STATUS_BUDGET_SECONDS
        results.append(
            report(
                "concurrent_status_during_metrics",
                concurrent_ok,
                f"median concurrent status {median_concurrent:.1f}s over 3 rounds "
                f"(budget {CONCURRENT_STATUS_BUDGET_SECONDS}s; rounds: {rounds})",
            )
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    failed = sum(1 for ok in results if not ok)
    print(
        f"\n{'PASS' if failed == 0 else 'FAIL'} validate_status_scaling: {len(results) - failed}/{len(results)} cases"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
