#!/usr/bin/env python3
"""Validate the second-consumer (orchestrator-neutral) allocation lifecycle (gh-160).

A scripted consumer acting as Omnigent drives pick -> lease -> consumption/outcome
report -> release through the stdlib reference client in
`examples/consumers/neutral_consumer.py`, which touches only documented neutral
`/v1` endpoints.

Requirements: the `metewright` console script installed in the active venv
(`pip install -e .`). Fixtures: a temporary config (one leasable seat, write
token via env var) and a temporary journal DB, both removed on exit; the serve
process is started on a free loopback port and terminated on exit.

Live mode: `--base-url URL` (token from $MW_CONSUMER_TOKEN, seat must have
leasable capacity) runs the same lifecycle + rejection cases against an existing
serve instead of spawning one; note it leaves a released allocation behind.

Prints PASS/FAIL per case and exits non-zero on any failure.
"""

import argparse
import json
import os
import re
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
CLIENT_PATH = ROOT / "examples" / "consumers" / "neutral_consumer.py"
DOC_PATH = ROOT / "docs" / "consumer-integration.md"
sys.path.insert(0, str(CLIENT_PATH.parent))

from neutral_consumer import AllocationClient, MetewrightError  # noqa: E402

WRITE_ENV = "MW_SECOND_CONSUMER_WRITE"
WRITE_VALUE = "second-consumer-validation-write-token"
REPORTER = "omnigent"
# Surfaces that exist only for the Underwright integration; a neutral consumer must not need them.
UNDERWRIGHT_ONLY = re.compile(r"underwright|uw-alloc|seat_states|seat_quota_windows|/v1/ship|metewright ship", re.I)

failures = 0


def report(name, ok, detail=""):
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail and not ok else ''}")
    return ok


def expect_error(call):
    try:
        return 0, call()
    except MetewrightError as exc:
        return exc.status, exc.body


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    raise RuntimeError("metewright console script is not installed (pip install -e .)")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fixture_observation(now):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-second-consumer-1",
        "idempotency_key": "second-consumer/claude/work/primary/1",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "second-consumer-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 20, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
        },
    }


def post_observation(base, document, token):
    request = urllib.request.Request(
        base + "/v1/observations",
        data=json.dumps(document).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.status


def wait_for_server(base, server, token):
    for _ in range(80):
        if server.poll() is not None:
            return False
        try:
            request = urllib.request.Request(base + "/v1/status", headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(request, timeout=1) as response:
                return response.status == 200
        except (OSError, urllib.error.URLError):
            time.sleep(0.1)
    return False


def static_checks():
    client_source = CLIENT_PATH.read_text(encoding="utf-8")
    used_paths = set(re.findall(r'"(/v1/[a-z/]*[a-z])"', client_source))
    used_paths |= {"/v1/allocations/{allocation_id}"} if "_allocation_path" in client_source else set()
    used_paths |= {
        "/v1/allocations/{allocation_id}/" + action for action in re.findall(r'_allocation_path\([^)]*"(\w+)"\)', client_source)
    }
    contract = json.loads((ROOT / "schemas" / "http-api.openapi.json").read_text(encoding="utf-8"))
    documented = set(contract.get("paths", {}))
    report(
        "positive: reference consumer uses only OpenAPI-documented /v1 endpoints",
        used_paths and used_paths <= documented,
        json.dumps(sorted(used_paths - documented)),
    )
    leaks = UNDERWRIGHT_ONLY.findall(client_source)
    report(
        "negative: reference consumer references no Underwright-only field or endpoint",
        not leaks,
        json.dumps(leaks),
    )
    doc = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.is_file() else ""
    required_terms = [
        "POST /v1/pick",
        "POST /v1/allocations/{allocation_id}/consumption",
        "POST /v1/allocations/{allocation_id}/release",
        "GET /v1/allocations/{allocation_id}",
        "outcome",
        "reporter",
        "foreign",
        "validate_second_consumer.py",
    ]
    missing = [term for term in required_terms if term not in doc]
    report("positive: consumer contract doc covers the full lifecycle and names this validator", not missing, str(missing))
    outcome_schema = contract.get("components", {}).get("schemas", {}).get("AllocationOutcome", {})
    report(
        "positive: OpenAPI documents the outcome record and its foreign provenance on Allocation",
        outcome_schema.get("additionalProperties") is False
        and "outcomes" in contract["components"]["schemas"]["Allocation"].get("properties", {}),
    )


def lifecycle(base, token):
    consumer = AllocationClient(base, reporter=REPORTER, token=token)
    estimated = {"unit": "requests", "amount": 30}

    with consumer.lease({}, estimated, harness="omnigent-runner", ttl_seconds=120) as lease:
        allocation_id = lease.allocation_id
        ok = report(
            "positive: second consumer's pick issues an active lease with an allocation_id",
            lease.lease.get("status") == "active" and bool(allocation_id) and bool(lease.seat),
            json.dumps(lease.pick_document),
        )
        if not ok:
            return
        zero = lease.report("requests", 0)
        used = lease.report("requests", 11, outcome="succeeded", detail="task completed")
        report(
            "positive: consumption + outcome reports accepted against the allocation_id",
            zero.get("accepted") is True and used.get("accepted") is True,
            json.dumps([zero, used]),
        )
        active = consumer.allocation(allocation_id)
    after = consumer.allocation(allocation_id)

    reports = after.get("consumption", {}).get("reports", [])
    report(
        "positive: GET /v1/allocations/{id} shows both consumption reports attributed to the allocation and reporter",
        len(reports) == 2
        and all(r.get("allocation_id") == allocation_id and r.get("reporter") == REPORTER for r in reports)
        and after["consumption"]["totals"] == [{"unit": "requests", "amount": 11}],
        json.dumps(after),
    )
    outcomes = after.get("outcomes", [])
    report(
        "positive: outcome is journaled against the allocation_id with foreign provenance",
        len(outcomes) == 1
        and outcomes[0]["status"] == "succeeded"
        and outcomes[0]["provenance"] == {"kind": "foreign", "source": REPORTER},
        json.dumps(outcomes),
    )
    report(
        "positive: lease was active during work and released on context exit",
        active["lease"]["status"] == "active" and after["lease"]["status"] == "released",
        json.dumps({"during": active["lease"], "after": after["lease"]}),
    )
    duplicate = consumer.release(allocation_id)
    report("positive: release is idempotent for the consumer", duplicate.get("duplicate") is True, json.dumps(duplicate))

    # ---- negative / contract rejections ----
    status, body = expect_error(lambda: consumer.report("alloc-foreign-never-leased", "requests", 3, outcome="failed"))
    report(
        "negative: consumption/outcome for an unleased (foreign) allocation_id is rejected 404",
        status == 404 and body.get("error") == "allocation_not_found",
        json.dumps([status, body]),
    )
    anonymous = AllocationClient(base, reporter=REPORTER, token=token)
    anonymous.reporter = None
    status, body = expect_error(
        lambda: anonymous._request(
            "POST",
            anonymous._allocation_path(allocation_id, "consumption"),
            {"unit": "requests", "amount": 1, "outcome": {"status": "succeeded"}},
        )
    )
    report("negative: an unattributed outcome (no reporter) is rejected 422", status == 422, json.dumps([status, body]))
    status, body = expect_error(
        lambda: consumer._request(
            "POST",
            consumer._allocation_path(allocation_id, "consumption"),
            {"unit": "requests", "amount": 1, "reporter": REPORTER, "outcome": {"status": "succeeded", "quality": 0.9}},
        )
    )
    report(
        "negative: quality scores are rejected (they stay on the consumer side of the boundary)",
        status == 422,
        json.dumps([status, body]),
    )
    status, body = expect_error(lambda: consumer.report(allocation_id, "requests", 1, outcome="great"))
    report("negative: unknown outcome status is rejected 422", status == 422, json.dumps([status, body]))
    status, body = expect_error(lambda: consumer.report(allocation_id, "requests", -1))
    report("negative: negative consumption is rejected 422", status == 422, json.dumps([status, body]))
    if token is None:
        print("SKIP negative: write-credential check (target serve has no write token configured)")
    else:
        unauthenticated = AllocationClient(base, reporter=REPORTER, token=None)
        status, body = expect_error(
            lambda: unauthenticated.pick({}, estimated, lease_ttl_seconds=60, harness="omnigent-runner")
        )
        report(
            "negative: a consumer without the write credential cannot take a lease",
            status == 401,
            json.dumps([status, body]),
        )
    final = consumer.allocation(allocation_id)
    report(
        "negative: rejected reports left the allocation's journaled reports unchanged",
        len(final["consumption"]["reports"]) == 2 and len(final["outcomes"]) == 1,
        json.dumps(final),
    )


def run_lifecycle(base, token):
    try:
        lifecycle(base, token)
    except (MetewrightError, OSError, KeyError) as exc:
        report("positive: second-consumer lifecycle completes without an unexpected error", False, repr(exc))


def local_serve():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "service": {"auth": {"write_env": WRITE_ENV}},
                    "seats": [
                        {
                            "provider": "claude",
                            "account": "work",
                            "seat": "primary",
                            "capabilities": {"context_tokens": 200000, "model_tier": "heavy", "features": ["chat"]},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = {**os.environ, WRITE_ENV: WRITE_VALUE}
        server = subprocess.Popen(
            [*cli_command(), "serve", "--db", str(tmp_path / "consumer.db"), "--config", str(config_path),
             "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            started = report("positive: local serve starts with write auth configured", wait_for_server(base, server, WRITE_VALUE))
            if not started:
                server.terminate()
                print(server.communicate(timeout=5)[1])
                return
            now = datetime.now(timezone.utc).replace(microsecond=0)
            report("positive: quota fixture ingested", post_observation(base, fixture_observation(now), WRITE_VALUE) == 201)
            run_lifecycle(base, WRITE_VALUE)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", help="run against an existing serve instead of spawning one")
    args = parser.parse_args()
    static_checks()
    if args.base_url:
        run_lifecycle(args.base_url, os.environ.get("MW_CONSUMER_TOKEN"))
    else:
        local_serve()
    if failures:
        print(f"FAIL: {failures} second-consumer validation case(s) failed")
        return 1
    print("PASS: all second-consumer validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
