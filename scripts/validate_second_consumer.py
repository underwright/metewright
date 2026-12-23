#!/usr/bin/env python3
"""Validate the second-consumer (orchestrator-neutral) allocation lifecycle (gh-160).

A scripted consumer acting as Omnigent drives pick -> lease -> consumption +
fit/outcome report -> release through the stdlib reference client in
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
import urllib.parse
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


def raw_request(base, path, method="GET", payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
        return exc.code, body


def dig(value, *keys):
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and isinstance(key, int) and -len(value) <= key < len(value):
            value = value[key]
        else:
            return None
    return value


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


def wait_for_server(base, server, token):
    for _ in range(80):
        if server.poll() is not None:
            return False
        try:
            code, _ = raw_request(base, "/v1/status", token=token)
            if code == 200:
                return True
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.1)
    return False


def static_checks():
    client_source = CLIENT_PATH.read_text(encoding="utf-8")
    used_paths = set(re.findall(r'"(/v1/[a-z/]*[a-z])"', client_source))
    used_paths |= {"/v1/allocations/{allocation_id}"} if "_allocation_path" in client_source else set()
    used_paths |= {
        "/v1/allocations/{allocation_id}/" + action
        for action in re.findall(r'_allocation_path\([^)]*"(\w+)"\)', client_source)
    }
    contract = json.loads((ROOT / "schemas" / "http-api.openapi.json").read_text(encoding="utf-8"))
    documented = set(contract.get("paths", {}))
    expected_paths = {
        "/v1/pick",
        "/v1/allocations/{allocation_id}",
        "/v1/allocations/{allocation_id}/consumption",
        "/v1/allocations/{allocation_id}/fit",
        "/v1/allocations/{allocation_id}/release",
    }
    report(
        "positive: reference consumer uses exactly the documented neutral lifecycle endpoints",
        used_paths == expected_paths and used_paths <= documented,
        json.dumps({"undocumented": sorted(used_paths - documented), "missing": sorted(expected_paths - used_paths)}),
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
        "POST /v1/allocations/{allocation_id}/fit",
        "POST /v1/allocations/{allocation_id}/release",
        "GET /v1/allocations/{allocation_id}",
        "outcome",
        "orchestrator",
        "foreign",
        "validate_second_consumer.py",
    ]
    missing = [term for term in required_terms if term not in doc]
    report(
        "positive: consumer contract doc covers the full lifecycle and names this validator", not missing, str(missing)
    )

    schemas = contract.get("components", {}).get("schemas", {})
    consumption = schemas.get("ConsumptionReportRequest", {})
    fit = schemas.get("FitReportRequest", {})
    consumption_props = set(consumption.get("properties", {}))
    report(
        "positive: OpenAPI separates measured consumption from foreign fit/outcome inference",
        consumption.get("additionalProperties") is False
        and "outcome" not in consumption_props
        and "reporter" not in consumption_props
        and fit.get("additionalProperties") is False
        and sorted(fit.get("required", [])) == ["orchestrator", "outcome"]
        and "/v1/allocations/{allocation_id}/fit" in documented,
    )

    captured = []

    def capture_request(method, path, payload):
        captured.append([method, path, payload])
        return {}

    probe = AllocationClient("http://consumer.test", reporter=REPORTER)
    probe._request = capture_request
    probe.pick({}, harness="omnigent-runner")
    probe.pick({})
    report(
        "positive: direct pick with a harness emits a lease request instead of dropping it",
        dig(captured, 0, 2, "lease", "harness") == "omnigent-runner"
        and "ttl_seconds" not in captured[0][2]["lease"]
        and "lease" not in captured[1][2],
        json.dumps(captured),
    )


def fit_history(base, token, identity, allocation_id):
    query = {"signal": "capability_signal", "seat": identity["seat"]}
    if identity.get("provider"):
        query["provider"] = identity["provider"]
    if identity.get("account") is not None:
        query["account"] = identity["account"]
    code, history = raw_request(base, "/v1/history?" + urllib.parse.urlencode(query), token=token)
    rows = [
        row
        for row in history.get("readings", [])
        if isinstance(row, dict) and dig(row, "facts", "allocation_id") == allocation_id
    ]
    return code, history, rows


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
        zero = lease.report_consumption("requests", 0)
        used = lease.report_consumption("requests", 11)
        fit_response = lease.report_fit(
            "success",
            task_class="second-consumer-validation",
            model="claude-sonnet",
            note="task completed",
        )
        report(
            "positive: measured consumption reports are accepted against the allocation_id",
            zero.get("accepted") is True and used.get("accepted") is True,
            json.dumps([zero, used]),
        )
        report(
            "positive: outcome/fit report is journaled against the allocation_id with orchestrator provenance",
            fit_response.get("status") == "ingested"
            and fit_response.get("allocation_id") == allocation_id
            and dig(fit_response, "provenance", "kind") == "inferred"
            and dig(fit_response, "provenance", "source") == "orchestrator:" + REPORTER
            and dig(fit_response, "signal", "facts", "allocation_id") == allocation_id
            and dig(fit_response, "signal", "facts", "outcome") == "success",
            json.dumps(fit_response),
        )
        active = consumer.allocation(allocation_id)
    after = consumer.allocation(allocation_id)

    reports = after.get("consumption", {}).get("reports", [])
    report(
        "positive: GET /v1/allocations/{id} shows both consumption reports attributed to the allocation",
        len(reports) == 2
        and all(r.get("allocation_id") == allocation_id for r in reports)
        and after["consumption"]["totals"] == [{"unit": "requests", "amount": 11}],
        json.dumps(after),
    )
    identity = after.get("lease", {}).get("identity", {})
    code, history, rows = fit_history(base, token, identity, allocation_id)
    report(
        "positive: fit/outcome observation is readable in the journal with foreign-source provenance "
        "and allocation join key",
        code == 200
        and len(rows) == 1
        and dig(rows, 0, "provenance", "kind") == "inferred"
        and dig(rows, 0, "provenance", "source") == "orchestrator:" + REPORTER
        and dig(rows, 0, "facts", "outcome") == "success",
        json.dumps(history),
    )
    seat_path = (
        "/v1/seats/"
        + urllib.parse.quote(identity.get("provider", ""), safe="")
        + "/"
        + urllib.parse.quote(identity.get("seat", ""), safe="")
    )
    if identity.get("account") is not None:
        seat_path += "?" + urllib.parse.urlencode({"account": identity["account"]})
    detail_code, detail = raw_request(base, seat_path, token=token)
    latest = dig(detail, "reported_fit", "latest") or []
    report(
        "positive: seat aggregate labels the consumer outcome as foreign inference without replacing "
        "declared capability facts",
        detail_code == 200
        and dig(detail, "declared_capabilities", "type") == "fact"
        and dig(detail, "reported_fit", "type") == "inference"
        and dig(detail, "reported_fit", "provenance", "kind") == "foreign"
        and any(item.get("allocation_id") == allocation_id for item in latest),
        json.dumps(detail),
    )
    report(
        "positive: lease was active during work and released on context exit",
        active["lease"]["status"] == "active" and after["lease"]["status"] == "released",
        json.dumps({"during": active["lease"], "after": after["lease"]}),
    )
    duplicate = consumer.release(allocation_id)
    report(
        "positive: release is idempotent for the consumer", duplicate.get("duplicate") is True, json.dumps(duplicate)
    )

    # ---- negative / contract rejections ----
    status, body = expect_error(lambda: consumer.report_consumption("alloc-foreign-never-leased", "requests", 3))
    report(
        "negative: consumption for an unleased (foreign) allocation_id is rejected 404",
        status == 404 and body.get("error") == "allocation_not_found",
        json.dumps([status, body]),
    )
    status, body = expect_error(lambda: consumer.report_fit("alloc-foreign-never-leased", "failure"))
    report(
        "negative: fit/outcome for an unleased (foreign) allocation_id is rejected 404",
        status == 404 and body.get("error") == "allocation_not_found",
        json.dumps([status, body]),
    )
    status, body = raw_request(
        base,
        consumer._allocation_path(allocation_id, "consumption"),
        "POST",
        {"unit": "requests", "amount": 1, "reporter": REPORTER, "outcome": {"status": "success"}},
        token,
    )
    report(
        "negative: outcome/reporter fields smuggled into measured consumption are rejected 422",
        status == 422 and body.get("error") == "invalid_consumption_report",
        json.dumps([status, body]),
    )
    missing_orchestrator = raw_request(
        base,
        consumer._allocation_path(allocation_id, "fit"),
        "POST",
        {"outcome": "success"},
        token,
    )
    quality_field = raw_request(
        base,
        consumer._allocation_path(allocation_id, "fit"),
        "POST",
        {"orchestrator": REPORTER, "outcome": "success", "quality": 0.9},
        token,
    )
    bad_fit = raw_request(
        base,
        consumer._allocation_path(allocation_id, "fit"),
        "POST",
        {"orchestrator": REPORTER, "outcome": "success", "fit": 1.5},
        token,
    )
    report(
        "negative: unattributed, quality-scored, or out-of-range fit reports are rejected 422",
        all(
            code == 422 and body.get("error") == "invalid_fit_report"
            for code, body in (missing_orchestrator, quality_field, bad_fit)
        ),
        json.dumps([missing_orchestrator, quality_field, bad_fit]),
    )
    status, body = expect_error(lambda: consumer.report_fit(allocation_id, "great"))
    report(
        "negative: unknown outcome status is rejected 422",
        status == 422 and body.get("error") == "invalid_fit_report",
        json.dumps([status, body]),
    )
    status, body = expect_error(lambda: consumer.report_consumption(allocation_id, "requests", -1))
    report(
        "negative: negative consumption is rejected 422",
        status == 422 and body.get("error") == "invalid_consumption_report",
        json.dumps([status, body]),
    )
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
    _, _, final_fit_rows = fit_history(base, token, identity, allocation_id)
    report(
        "negative: rejected reports left the allocation consumption and fit journal unchanged",
        len(final["consumption"]["reports"]) == 2 and len(final_fit_rows) == 1,
        json.dumps({"allocation": final, "fit_rows": final_fit_rows}),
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
            [
                *cli_command(),
                "serve",
                "--db",
                str(tmp_path / "consumer.db"),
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
            env=env,
        )
        try:
            started = report(
                "positive: local serve starts with write auth configured", wait_for_server(base, server, WRITE_VALUE)
            )
            if not started:
                server.terminate()
                print(server.communicate(timeout=5)[1])
                return
            now = datetime.now(timezone.utc).replace(microsecond=0)
            code, body = raw_request(base, "/v1/observations", "POST", fixture_observation(now), WRITE_VALUE)
            report("positive: quota fixture ingested", code == 201, json.dumps(body))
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
