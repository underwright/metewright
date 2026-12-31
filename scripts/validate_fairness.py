#!/usr/bin/env python3
"""gh-161 validator: per-consumer attribution, fair-share pick de-ranking, pacing advice.

Self-contained: spins up `python -m metewright serve` from this checkout on a
free loopback port against a temp DB + temp config, seeds quota fixtures, and
tears everything down. Requires only the repo's Python deps (no network, no
credentials, no shared state).

    python scripts/validate_fairness.py

Prints PASS/FAIL per case and exits non-zero on any failure.

Positive cases
  P1 two consumers leasing the same seat are distinguishable in GET /v1/allocations
     and in their consumption reports (AC1)
  P2 consumer whose configured share is consumed: pick de-ranks the shared seat while a
     sibling consumer still picks it first, and the lease carries attribution (AC2)
  P3 constraints.enforce_fair_share excludes the over-share seat for that consumer (AC2)
  P4 forecast surfaces sustainable-rate pacing per seat window (with per-consumer rates);
     a cold-start seat stays `unknown` (AC3)
  P5 /v1/status and seat detail carry a per-consumer breakdown for the shared seat only
Negative cases
  N1 no consumer config: pick output is byte-identical with and without a consumer,
     and identical to a config with fair_share removed (AC4)
  N2 malformed consumer is rejected (422)
  N3 invalid fair_share config (shares sum > 1, unknown field) is rejected
  N4 invalid /v1/allocations status filter is rejected (400)
"""

import copy
import json
import os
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

from metewright.api import pick_document  # noqa: E402
from metewright.config import validate_config_document  # noqa: E402
from metewright.store import ObservationStore  # noqa: E402

FAILURES = []


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail and not ok else ''}")
    if not ok:
        FAILURES.append(name)
    return ok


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


SHARED = {"provider": "claude", "account": "team", "seat": "shared"}
SPARE = {"provider": "claude", "account": "team", "seat": "spare"}
COLD = {"provider": "claude", "account": "team", "seat": "cold"}
FAIR_SHARE = {"shares": {"team-a": 0.5, "team-b": 0.5}}


def config_document(with_fair_share=True):
    shared = {**SHARED}
    if with_fair_share:
        shared["fair_share"] = copy.deepcopy(FAIR_SHARE)
    return {"schema_version": "metewright.config.v1", "seats": [shared, {**SPARE}, {**COLD}]}


def quota_observation(identity, used, now, sequence, reset_at=None):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-fairness-{identity['seat']}-{sequence}",
        "idempotency_key": f"fairness-validation/{identity['seat']}/{sequence}",
        "identity": {**identity, "observer": {"node": "node-a", "harness": "fixture-harness"}},
        "provenance": {"kind": "probe", "source": "fairness-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": 100, "reset_at": iso(reset_at or now + timedelta(hours=5))},
        },
    }


def seat_of(candidate):
    return candidate["identity"]["seat"]


def start_server(db_path, config_path):
    port = free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "metewright",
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
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT),
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.poll() is not None:
            break
        try:
            if request_json(base + "/v1/status")[0] == 200:
                return server, base
        except (OSError, json.JSONDecodeError):
            time.sleep(0.1)
    server.kill()
    raise RuntimeError("metewright serve did not start: " + (server.stderr.read() if server.stderr else ""))


def lease_pick(base, consumer):
    return request_json(
        base + "/v1/pick",
        "POST",
        {
            "consumer": consumer,
            "estimated_cost": {"unit": "requests", "amount": 5},
            "lease": {"ttl_seconds": 600, "harness": "fixture-harness"},
        },
    )


def http_cases(base, now):
    window_reset = now + timedelta(hours=5)
    for identity, used in ((SHARED, 10), (SPARE, 80)):
        code, body = request_json(
            base + "/v1/observations", "POST", quota_observation(identity, used, now, 1, reset_at=window_reset)
        )
        if code != 201:
            raise RuntimeError(f"fixture ingest failed: {code} {body}")

    # team-a leases the shared seat (best fit), then reports 55 requests: > its 50% share of 100.
    code, a_pick = lease_pick(base, "team-a")
    a_lease = a_pick.get("lease", {})
    a_ok = code == 200 and a_lease.get("status") == "active" and a_lease.get("identity", {}).get("seat") == "shared"
    report("P2 setup: team-a leases shared seat first while within share", a_ok, json.dumps(a_pick)[:400])
    a_id = a_lease.get("allocation_id")
    code, a_report = request_json(
        base + f"/v1/allocations/{a_id}/consumption", "POST", {"unit": "requests", "amount": 55}
    )
    report(
        "P1 consumption report for team-a is attributed",
        code == 201 and a_report.get("consumer") == "team-a",
        str(a_report),
    )
    request_json(base + f"/v1/allocations/{a_id}/release", "POST", {})
    # Real usage moved: shared now 65/100, spare still 80/100 → shared still has the best raw fit.
    request_json(
        base + "/v1/observations",
        "POST",
        quota_observation(SHARED, 65, now + timedelta(seconds=1), 2, reset_at=window_reset),
    )

    code, b_pick = lease_pick(base, "team-b")
    b_lease = b_pick.get("lease", {})
    report(
        "P2 sibling team-b still leases the shared seat first, with attribution",
        code == 200
        and b_lease.get("identity", {}).get("seat") == "shared"
        and b_lease.get("consumer") == "team-b"
        and seat_of(b_pick["candidates"][0]) == "shared"
        and b_pick["candidates"][0]["fair_share"]["status"] == "within_share",
        json.dumps(b_pick)[:600],
    )
    b_id = b_lease.get("allocation_id")
    request_json(base + f"/v1/allocations/{b_id}/consumption", "POST", {"unit": "requests", "amount": 3})

    code, a_rank = request_json(base + "/v1/pick", "POST", {"consumer": "team-a"})
    shared_a = next((c for c in a_rank.get("candidates", []) if seat_of(c) == "shared"), None)
    report(
        "P2 over-share team-a: shared seat de-ranked below spare",
        code == 200
        and seat_of(a_rank["candidates"][0]) == "spare"
        and shared_a is not None
        and shared_a["fair_share"]["status"] == "share_consumed"
        and shared_a["fair_share"]["basis"] == "quota_limit"
        and "fair_share_consumed_deranked" in shared_a["inference"]["reasons"],
        json.dumps(a_rank)[:800],
    )
    code, b_rank = request_json(base + "/v1/pick", "POST", {"consumer": "team-b"})
    report(
        "P2 sibling team-b ranking still puts shared first",
        code == 200 and seat_of(b_rank["candidates"][0]) == "shared",
        json.dumps(b_rank)[:600],
    )
    code, a_enforced = request_json(
        base + "/v1/pick", "POST", {"consumer": "team-a", "constraints": {"enforce_fair_share": True}}
    )
    excluded = {e["identity"]["seat"]: e["reasons"] for e in a_enforced.get("excluded", [])}
    report(
        "P3 enforce_fair_share excludes the over-share seat for team-a",
        code == 200
        and "fair_share_consumed" in excluded.get("shared", [])
        and all(seat_of(c) != "shared" for c in a_enforced["candidates"]),
        json.dumps(a_enforced)[:600],
    )

    code, listing = request_json(base + "/v1/allocations?provider=claude&seat=shared")
    consumers = [item["lease"].get("consumer") for item in listing.get("allocations", [])]
    report_consumers = [
        r.get("consumer") for item in listing.get("allocations", []) for r in item["consumption"]["reports"]
    ]
    report(
        "P1 GET /v1/allocations distinguishes both consumers on the same seat",
        code == 200 and consumers == ["team-a", "team-b"] and report_consumers == ["team-a", "team-b"],
        json.dumps(listing)[:600],
    )
    code, only_b = request_json(base + "/v1/allocations?consumer=team-b")
    report(
        "P1 GET /v1/allocations?consumer= filters by consumer",
        code == 200 and [i["lease"]["consumer"] for i in only_b["allocations"]] == ["team-b"],
        json.dumps(only_b)[:400],
    )

    code, forecast = request_json(base + "/v1/forecast?horizon=24h")
    seats = {s["identity"]["seat"]: s for s in forecast.get("seats", [])}
    pacing = seats.get("shared", {}).get("inference", {}).get("pacing", {})
    per_consumer = {c["consumer"]: c for c in pacing.get("consumers", [])}
    rate = pacing.get("sustainable_rate_per_hour")
    report(
        "P4 forecast pacing: sustainable rate ≈ remaining/time-to-reset for shared seat",
        code == 200
        and pacing.get("status") == "ok"
        and pacing.get("remaining") == 35
        and isinstance(rate, (int, float))
        and 6.9 < rate < 7.2
        and per_consumer.get("team-a", {}).get("remaining_allowance") == 0
        and per_consumer.get("team-b", {}).get("remaining_allowance") == 35,
        json.dumps(pacing),
    )
    cold_pacing = seats.get("cold", {}).get("inference", {}).get("pacing", {})
    report(
        "P4 cold-start seat pacing stays unknown",
        cold_pacing.get("status") == "unknown" and cold_pacing.get("sustainable_rate_per_hour") is None,
        json.dumps(cold_pacing),
    )

    code, status = request_json(base + "/v1/status")
    status_seats = {s["identity"]["seat"]: s for s in status.get("seats", [])}
    breakdown = status_seats.get("shared", {}).get("consumers", {})
    names = [c["consumer"] for c in breakdown.get("consumers", [])]
    report(
        "P5 /v1/status per-consumer breakdown on shared seat; none on unshared seats",
        code == 200
        and names == ["team-a", "team-b"]
        and "consumers" not in status_seats.get("spare", {})
        and "consumers" not in status_seats.get("cold", {}),
        json.dumps(breakdown)[:600],
    )
    code, detail = request_json(base + "/v1/seats/claude/shared?account=team")
    report(
        "P5 seat detail carries the per-consumer breakdown",
        code == 200 and [c["consumer"] for c in detail.get("consumers", {}).get("consumers", [])] == names,
        json.dumps(detail)[:400],
    )

    code, bad = request_json(base + "/v1/pick", "POST", {"consumer": "bad consumer!"})
    report("N2 malformed consumer is rejected with 422", code == 422, f"{code} {bad}")
    code, bad = request_json(base + "/v1/allocations?status=bogus")
    report("N4 invalid allocation status filter is rejected with 400", code == 400, f"{code} {bad}")


def byte_identity_cases(db_path, now):
    """AC4: seats without consumer config rank exactly as before (in-process, fixed clock)."""
    store = ObservationStore(db_path)
    try:
        plain = config_document(with_fair_share=False)
        shared_cfg = config_document(with_fair_share=True)
        request = {"estimated_cost": {"unit": "requests", "amount": 5}}
        baseline = json.dumps(pick_document(store, plain, request, now), sort_keys=True)
        with_consumer = json.dumps(pick_document(store, plain, {**request, "consumer": "team-a"}, now), sort_keys=True)
        fair_no_consumer = json.dumps(pick_document(store, shared_cfg, request, now), sort_keys=True)
        report("N1 no fair_share config: consumer does not change pick bytes", baseline == with_consumer)
        report("N1 fair_share config but no consumer: pick bytes unchanged", baseline == fair_no_consumer)
        report("N1 unconfigured pick carries no fair_share fields", '"fair_share"' not in baseline)
    finally:
        store.close()


def config_cases():
    for label, block in (
        ("shares sum > 1", {"shares": {"a": 0.7, "b": 0.6}}),
        ("unknown field", {"shares": {"a": 0.5}, "bogus": 1}),
        ("shares and weights together", {"shares": {"a": 0.5}, "weights": {"a": 1}}),
    ):
        document = config_document()
        document["seats"][0]["fair_share"] = block
        try:
            validate_config_document(document)
            rejected = False
        except ValueError:
            rejected = True
        report(f"N3 invalid fair_share config rejected ({label})", rejected)
    try:
        validate_config_document(config_document())
        accepted = True
    except ValueError as exc:
        accepted = False
        print(exc)
    report("P0 valid fair_share config accepted", accepted)


def main():
    config_cases()
    with tempfile.TemporaryDirectory(prefix="mw-fairness-") as tmp:
        db_path = Path(tmp) / "metewright.db"
        config_path = Path(tmp) / "config.json"
        config_path.write_text(json.dumps(config_document()), encoding="utf-8")
        now = datetime.now(timezone.utc).replace(microsecond=0)
        server, base = start_server(db_path, config_path)
        try:
            http_cases(base, now)
        finally:
            server.terminate()
            server.wait(timeout=10)
        byte_identity_cases(db_path, now + timedelta(seconds=5))
    if FAILURES:
        print(f"FAIL validate_fairness: {len(FAILURES)} case(s) failed")
        return 1
    print("PASS validate_fairness: all cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
