#!/usr/bin/env python3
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

from metewright.store import LeaseUnavailableError, ObservationStore  # noqa: E402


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
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fixture_observation(now):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-allocation-validation-1",
        "idempotency_key": "allocation-validation/claude/work/primary/1",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "allocation-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 50, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
        },
    }


def wait_for_server(base, server):
    for _ in range(50):
        if server.poll() is not None:
            return False
        try:
            code, _body = request_json(base + "/v1/status")
            return code == 200
        except (OSError, json.JSONDecodeError):
            time.sleep(0.1)
    return False


def validate_http_flow(config_path, db_path):
    failures = 0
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
        started = wait_for_server(base, server)
        failures += not report("positive: allocation validation service starts", started)
        if not started:
            return failures + 1

        now = datetime.now(timezone.utc).replace(microsecond=0)
        ingest = request_json(base + "/v1/observations", "POST", fixture_observation(now))
        failures += not report(
            "positive: quota fixture is ingested for lease validation", ingest[0] == 201, str(ingest)
        )

        pick_request = {
            "requirements": {},
            "estimated_cost": {"unit": "requests", "amount": 30},
            "lease": {"ttl_seconds": 60, "harness": "validation-harness"},
        }
        first = request_json(base + "/v1/pick", "POST", pick_request)
        lease = first[1].get("lease", {}) if first[0] == 200 else {}
        allocation_id = lease.get("allocation_id")
        first_ok = (
            first[0] == 200
            and lease.get("status") == "active"
            and allocation_id
            and lease.get("identity", {}).get("seat") == "primary"
            and lease.get("harness") == "validation-harness"
            and lease.get("estimated_cost") == {"unit": "requests", "amount": 30}
            and first[1]["candidates"][0].get("allocation_id") == allocation_id
        )
        failures += not report(
            "positive: lease-requested pick issues an active allocation lease on the selected seat",
            first_ok,
            json.dumps(first),
        )

        second = request_json(base + "/v1/pick", "POST", pick_request)
        second_ok = (
            second[0] == 200
            and second[1].get("lease", {}).get("status") == "unavailable"
            and second[1].get("lease", {}).get("allocation_id") is None
            and not second[1].get("candidates")
            and any(
                "estimated_cost_exceeds_remaining_capacity" in item.get("reasons", [])
                for item in second[1].get("excluded", [])
            )
        )
        failures += not report(
            "negative: a parallel lease request cannot overcommit capacity already reserved by the first lease",
            second_ok,
            json.dumps(second),
        )

        allocation_url = base + "/v1/allocations/" + allocation_id
        initial_allocation = request_json(allocation_url)
        initial_ok = (
            initial_allocation[0] == 200
            and initial_allocation[1]["lease"]["allocation_id"] == allocation_id
            and initial_allocation[1]["lease"]["identity"]["seat"] == "primary"
            and initial_allocation[1]["lease"]["harness"] == "validation-harness"
            and initial_allocation[1]["consumption"]["reports"] == []
        )
        failures += not report(
            "positive: allocation is queryable by allocation_id with seat, harness, and estimated cost join facts",
            initial_ok,
            json.dumps(initial_allocation),
        )

        zero_report = request_json(allocation_url + "/consumption", "POST", {"unit": "requests", "amount": 0})
        usage_report = request_json(allocation_url + "/consumption", "POST", {"unit": "requests", "amount": 12.5})
        after_reports = request_json(allocation_url)
        totals = after_reports[1].get("consumption", {}).get("totals", []) if after_reports[0] == 200 else []
        reports_ok = (
            zero_report[0] == 201
            and usage_report[0] == 201
            and len(after_reports[1].get("consumption", {}).get("reports", [])) == 2
            and totals == [{"unit": "requests", "amount": 12.5}]
        )
        failures += not report(
            "positive: consumption reports including zero are stored and queryable by allocation_id",
            reports_ok,
            json.dumps({"zero": zero_report, "usage": usage_report, "allocation": after_reports}),
        )

        release = request_json(allocation_url + "/release", "POST", {})
        duplicate_release = request_json(allocation_url + "/release", "POST", {})
        release_ok = (
            release[0] == 200
            and release[1].get("status") == "released"
            and duplicate_release[0] == 200
            and duplicate_release[1].get("duplicate") is True
        )
        failures += not report(
            "positive: lease release is explicit and idempotent",
            release_ok,
            json.dumps({"release": release, "duplicate": duplicate_release}),
        )

        third = request_json(base + "/v1/pick", "POST", pick_request)
        third_ok = (
            third[0] == 200
            and third[1].get("lease", {}).get("status") == "active"
            and third[1].get("lease", {}).get("allocation_id") != allocation_id
        )
        failures += not report(
            "positive: released lease capacity can be leased again",
            third_ok,
            json.dumps(third),
        )

        invalid_report = request_json(allocation_url + "/consumption", "POST", {"unit": "requests", "amount": -1})
        failures += not report(
            "negative: negative consumption is rejected; zero remains valid but negative fabrication is not",
            invalid_report[0] == 422,
            json.dumps(invalid_report),
        )
        unknown_report = request_json(
            base + "/v1/allocations/alloc-does-not-exist/consumption",
            "POST",
            {"unit": "requests", "amount": 0},
        )
        failures += not report(
            "negative: consumption for an unknown allocation_id is rejected",
            unknown_report[0] == 404,
            json.dumps(unknown_report),
        )
        invalid_lease = request_json(
            base + "/v1/pick",
            "POST",
            {**pick_request, "lease": {"ttl_seconds": 0, "harness": "validation-harness"}},
        )
        failures += not report(
            "negative: invalid lease TTL is rejected before mutation",
            invalid_lease[0] == 422,
            json.dumps(invalid_lease),
        )
        nan_cost = request_json(
            base + "/v1/pick",
            "POST",
            {**pick_request, "estimated_cost": {"unit": "requests", "amount": float("nan")}},
        )
        failures += not report(
            "negative: non-finite estimated cost is rejected before lease mutation",
            nan_cost[0] == 422,
            json.dumps(nan_cost),
        )
        nan_report = request_json(allocation_url + "/consumption", "POST", {"unit": "requests", "amount": float("nan")})
        failures += not report(
            "negative: non-finite consumption is rejected rather than corrupting allocation totals",
            nan_report[0] == 422,
            json.dumps(nan_report),
        )
        unknown_action = request_json(allocation_url + "/not-an-action", "POST", {})
        failures += not report(
            "negative: unknown allocation actions are rejected as not found rather than parsed as observations",
            unknown_action[0] == 404,
            json.dumps(unknown_action),
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
    return failures


def validate_expiry():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    store = ObservationStore(":memory:")
    try:
        lease = store.issue_lease(
            "claude",
            "work",
            "primary",
            "expiry-harness",
            {"unit": "requests", "amount": 5},
            1,
            now,
            10,
        )
        later = now + timedelta(seconds=2)
        expired = store.get_allocation(lease["allocation_id"], later)
        active_after_expiry = store.active_lease_reservations("claude", "work", "primary", later)
        try:
            replacement = store.issue_lease(
                "claude",
                "work",
                "primary",
                "expiry-harness",
                {"unit": "requests", "amount": 5},
                10,
                later,
                10,
            )
            replacement_ok = replacement["status"] == "active"
            replacement_error = ""
        except LeaseUnavailableError as exc:
            replacement_ok = False
            replacement_error = str(exc)
        ok = expired["lease"]["status"] == "expired" and not active_after_expiry and replacement_ok
        detail = json.dumps({"expired": expired, "active": active_after_expiry, "replacement_error": replacement_error})
        return report(
            "positive: expired leases release capacity automatically and negative deadlock does not occur",
            ok,
            detail,
        )
    finally:
        store.close()


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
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
        failures += validate_http_flow(config_path, tmp_path / "allocation.db")

    failures += not validate_expiry()

    contract = json.loads((ROOT / "schemas" / "http-api.openapi.json").read_text(encoding="utf-8"))
    paths = contract.get("paths", {})
    contract_ok = (
        "/v1/allocations/{allocation_id}" in paths
        and "/v1/allocations/{allocation_id}/release" in paths
        and "/v1/allocations/{allocation_id}/consumption" in paths
        and "lease" in contract.get("components", {}).get("schemas", {}).get("PickRequest", {}).get("properties", {})
    )
    failures += not report(
        "positive: OpenAPI contract documents lease pick and allocation join endpoints",
        contract_ok,
        json.dumps(sorted(paths)),
    )

    if failures:
        print(f"FAIL: {failures} allocation validation case(s) failed")
        return 1
    print("PASS: all allocation validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
