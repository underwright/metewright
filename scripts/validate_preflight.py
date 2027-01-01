#!/usr/bin/env python3
"""Validator for gh-201: deterministic preflight contract.

Uses an ephemeral loopback service and synthetic seats/observations only — no
live provider credentials. Positive coverage proves one demand evaluates
identically through HTTP and CLI, feasible capacity returns AVAILABLE with a
decision id and evidence references, unknown evidence never outranks feasible
capacity, overlapping windows name the blocking constraint and exit as
constrained/waiting (2), and coordinated reservations reduce headroom without
double-counting consumption already reflected in the reading. Negative coverage
proves strict stale evidence is UNKNOWN with a distinct CLI exit, disabled
seats stay DISABLED with fresh quota evidence, out-of-scope units are
422/exit 4, and transport failure is
exit 5.
"""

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
WRITE_TOKEN = "preflight-write-token-123"
READ_TOKEN = "preflight-read-token-456"
PROVIDER = "synthetic"
ACCOUNT = "acct"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    checkout_python = ROOT / ".venv" / "bin" / "python"
    if checkout_python.is_file():
        return [str(checkout_python), "-m", "metewright"]
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}
    except (OSError, TimeoutError):
        return 0, {}


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(
    observation_id,
    seat,
    *,
    used,
    limit,
    observed_at,
    stale_after,
    reset_at,
    kind="rolling",
    duration="PT5H",
):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": observation_id,
        "identity": {
            "provider": PROVIDER,
            "account": ACCOUNT,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "synthetic-cli"},
        },
        "provenance": {"kind": "probe", "source": "opencode-usage-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(stale_after),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": kind, "duration": duration},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def demand(demand_id, amount=10):
    return {
        "schema_version": "metewright.demand.v1",
        "demand_id": demand_id,
        "idempotency_key": f"idem-{demand_id}",
        "consumer": "preflight-validator",
        "issued_at": iso(datetime.now(timezone.utc) - timedelta(seconds=5)),
        "labels": {"workload": "synthetic", "stage": "validation"},
        "join_keys": {"work_id": f"work-{demand_id}", "attempt_id": "attempt-1"},
        "requirements": {
            "model_tier": "medium",
            "effort": {"unit": "requests", "amount": amount},
            "capacity": {
                "subscription": {"unit": "requests", "amount": amount},
                "concurrency": {"sessions": 1},
            },
        },
    }


def candidate(seat):
    return {"provider": PROVIDER, "account": ACCOUNT, "seat": seat}


def strip_times(document):
    def strip(value):
        if isinstance(value, dict):
            return {key: strip(child) for key, child in value.items() if key not in {"generated_at", "evaluated_at"}}
        if isinstance(value, list):
            return [strip(child) for child in value]
        return value

    return strip(document)


def run_cli(base, db_path, config_path, demand_path, candidates_path=None, mode="strict"):
    command = [
        *cli_command(),
        "preflight",
        "--db",
        str(db_path),
        "--config",
        str(config_path),
        "--demand",
        str(demand_path),
        "--mode",
        mode,
        "--json",
    ]
    if base is not None:
        command.extend(["--base-url", base, "--token", READ_TOKEN])
    if candidates_path is not None:
        command.extend(["--candidates", str(candidates_path)])
    return subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=10)


def main():
    failures = 0
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_PREFLIGHT_WRITE", "read_env": "MW_PREFLIGHT_READ"}},
        "seats": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "preflight.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, MW_PREFLIGHT_WRITE=WRITE_TOKEN, MW_PREFLIGHT_READ=READ_TOKEN)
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
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            ready = False
            for _ in range(80):
                if server.poll() is not None:
                    break
                status_code, _ = request_json(f"{base}/v1/status", token=READ_TOKEN)
                if status_code == 200:
                    ready = True
                    break
                time.sleep(0.1)
            if not ready:
                output = server.stdout.read() if server.stdout else ""
                failures += not report("service starts for synthetic preflight validation", False, output[-500:])
                return 1

            now = datetime.now(timezone.utc)
            fresh_observed = now - timedelta(minutes=2)
            fresh_stale = now + timedelta(minutes=10)
            reset = now + timedelta(hours=2)
            for seat, tier in (
                ("fit", "heavy"),
                ("unknown", "heavy"),
                ("stale", "heavy"),
                ("disabled", "heavy"),
                ("windows", "heavy"),
            ):
                code, body = request_json(
                    f"{base}/v1/seats",
                    "PUT",
                    {
                        "provider": PROVIDER,
                        "account": ACCOUNT,
                        "seat": seat,
                        "capabilities": {"model_tier": tier, "context_tokens": 200000, "max_concurrency": 2},
                    },
                    token=WRITE_TOKEN,
                )
                failures += not report(f"fixture seat {seat} registers", code in {200, 201}, json.dumps(body))
            code, body = request_json(
                f"{base}/v1/seats",
                "PUT",
                {
                    "provider": PROVIDER,
                    "account": ACCOUNT,
                    "seat": "lease",
                    "capabilities": {
                        "model_tier": "heavy",
                        "context_tokens": 200000,
                        "max_concurrency": 2,
                        "features": ["lease-validation"],
                    },
                },
                token=WRITE_TOKEN,
            )
            failures += not report("fixture seat lease registers", code in {200, 201}, json.dumps(body))

            observations = [
                quota_observation(
                    "fit-quota-1",
                    "fit",
                    used=20,
                    limit=100,
                    observed_at=fresh_observed,
                    stale_after=fresh_stale,
                    reset_at=reset,
                ),
                quota_observation(
                    "lease-quota-before",
                    "lease",
                    used=50,
                    limit=100,
                    observed_at=fresh_observed,
                    stale_after=fresh_stale,
                    reset_at=reset,
                ),
                quota_observation(
                    "stale-quota-1",
                    "stale",
                    used=20,
                    limit=100,
                    observed_at=now - timedelta(hours=2),
                    stale_after=now - timedelta(minutes=30),
                    reset_at=reset,
                ),
                quota_observation(
                    "disabled-quota-1",
                    "disabled",
                    used=1,
                    limit=100,
                    observed_at=fresh_observed,
                    stale_after=fresh_stale,
                    reset_at=reset,
                ),
                quota_observation(
                    "windows-five-hour",
                    "windows",
                    used=95,
                    limit=100,
                    observed_at=fresh_observed,
                    stale_after=fresh_stale,
                    reset_at=reset,
                    kind="rolling",
                    duration="PT5H",
                ),
                quota_observation(
                    "windows-weekly",
                    "windows",
                    used=100,
                    limit=1000,
                    observed_at=fresh_observed,
                    stale_after=fresh_stale,
                    reset_at=now + timedelta(days=4),
                    kind="rolling",
                    duration="P7D",
                ),
            ]
            for observation in observations:
                code, body = request_json(f"{base}/v1/observations", "POST", observation, token=WRITE_TOKEN)
                failures += not report(
                    f"fixture observation {observation['observation_id']} ingests", code == 201, json.dumps(body)
                )

            code, body = request_json(
                f"{base}/v1/seats/{PROVIDER}/disabled?account={ACCOUNT}", "DELETE", token=WRITE_TOKEN
            )
            failures += not report("fixture disabled seat is disabled", code == 200, json.dumps(body))

            pick_lease = {
                "requirements": {"features": ["lease-validation"]},
                "estimated_cost": {"unit": "requests", "amount": 20},
                "lease": {"ttl_seconds": 300},
            }
            code, lease_pick = request_json(f"{base}/v1/pick", "POST", pick_lease, token=WRITE_TOKEN)
            allocation_id = (lease_pick.get("lease") or {}).get("allocation_id")
            failures += not report(
                "fixture coordinated lease is issued against lease seat",
                code == 200 and isinstance(allocation_id, str),
                json.dumps({"status": code, "body": lease_pick})[:800],
            )
            if allocation_id:
                code, consumption = request_json(
                    f"{base}/v1/allocations/{allocation_id}/consumption",
                    "POST",
                    {"unit": "requests", "amount": 10},
                    token=WRITE_TOKEN,
                )
                failures += not report(
                    "fixture lease consumption report is accepted",
                    code == 201,
                    json.dumps({"status": code, "body": consumption}),
                )
                reflected_at = datetime.now(timezone.utc) + timedelta(seconds=1)
                reflected = quota_observation(
                    "lease-quota-after",
                    "lease",
                    used=60,
                    limit=100,
                    observed_at=reflected_at,
                    stale_after=fresh_stale + timedelta(seconds=2),
                    reset_at=reset,
                )
                code, body = request_json(f"{base}/v1/observations", "POST", reflected, token=WRITE_TOKEN)
                failures += not report(
                    "fixture post-consumption quota reading ingests",
                    code == 201,
                    json.dumps({"status": code, "body": body}),
                )

            lease_candidates = tmp_path / "lease-candidates.json"
            lease_candidates.write_text(json.dumps([candidate("lease")]), encoding="utf-8")
            for amount, expected in ((25, "AVAILABLE"), (35, "CONSTRAINED")):
                lease_request = {
                    "schema_version": "metewright.preflight-request.v1",
                    "mode": "strict",
                    "demand": demand(f"lease-{amount}", amount),
                    "candidates": [candidate("lease")],
                }
                code, lease_doc = request_json(f"{base}/v1/preflight", "POST", lease_request, token=READ_TOKEN)
                lease_first = (lease_doc.get("candidates") or [{}])[0]
                subscription = next(
                    (item for item in lease_first.get("constraints", []) if item.get("class") == "subscription"), {}
                )
                failures += not report(
                    f"positive: lease accounting demand {amount} is {expected} without consumption double-count",
                    code == 200
                    and lease_first.get("outcome") == expected
                    and subscription.get("observed_remaining") == 40.0
                    and subscription.get("active_reservations") == 10.0
                    and subscription.get("headroom") == 30.0,
                    json.dumps({"status": code, "body": lease_doc})[:1200],
                )

            fit_candidates = tmp_path / "fit-candidates.json"
            fit_candidates.write_text(json.dumps([candidate("fit")]), encoding="utf-8")
            all_candidates = tmp_path / "all-candidates.json"
            all_candidates.write_text(json.dumps([candidate("unknown"), candidate("fit")]), encoding="utf-8")
            stale_candidates = tmp_path / "stale-candidates.json"
            stale_candidates.write_text(json.dumps([candidate("stale")]), encoding="utf-8")
            disabled_candidates = tmp_path / "disabled-candidates.json"
            disabled_candidates.write_text(json.dumps([candidate("disabled")]), encoding="utf-8")
            windows_candidates = tmp_path / "windows-candidates.json"
            windows_candidates.write_text(json.dumps([candidate("windows")]), encoding="utf-8")

            positive_demand_path = tmp_path / "positive-demand.json"
            positive_demand_path.write_text(json.dumps(demand("positive", 10)), encoding="utf-8")
            positive_request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": "strict",
                "demand": demand("positive", 10),
                "candidates": [candidate("fit")],
            }
            code, http_doc = request_json(f"{base}/v1/preflight", "POST", positive_request, token=READ_TOKEN)
            positive_shape = (
                code == 200
                and http_doc.get("schema_version") == "metewright.preflight.v1"
                and http_doc.get("outcome") == "AVAILABLE"
                and isinstance(http_doc.get("decision_id"), str)
                and http_doc["decision_id"].startswith("preflight-")
                and http_doc.get("policy_version") == "preflight-policy-v1"
                and http_doc.get("candidates")
                and http_doc["candidates"][0].get("outcome") == "AVAILABLE"
                and http_doc["candidates"][0].get("evidence_refs")
                and http_doc["candidates"][0].get("resource", {}).get("resource_key")
            )
            failures += not report(
                "positive: fitting strict demand is AVAILABLE with decision id, resource and evidence refs",
                positive_shape,
                json.dumps({"status": code, "body": http_doc}),
            )

            unauth_code, unauth_body = request_json(f"{base}/v1/preflight", "POST", positive_request)
            failures += not report(
                "negative: preflight requires read authorization when read auth is configured",
                unauth_code == 401,
                json.dumps({"status": unauth_code, "body": unauth_body}),
            )

            cli_positive = run_cli(base, db_path, config_path, positive_demand_path, fit_candidates)
            cli_local = run_cli(None, db_path, config_path, positive_demand_path, fit_candidates)
            cli_doc = {}
            cli_local_doc = {}
            if cli_positive.stdout.strip():
                try:
                    cli_doc = json.loads(cli_positive.stdout)
                except json.JSONDecodeError:
                    cli_doc = {}
            if cli_local.stdout.strip():
                try:
                    cli_local_doc = json.loads(cli_local.stdout)
                except json.JSONDecodeError:
                    cli_local_doc = {}
            failures += not report(
                "positive: HTTP-mode and local CLI both exit 0 for AVAILABLE",
                cli_positive.returncode == 0 and cli_local.returncode == 0,
                f"remote_rc={cli_positive.returncode} local_rc={cli_local.returncode} "
                f"stderr={cli_positive.stderr[-200:] + cli_local.stderr[-200:]}",
            )
            failures += not report(
                "positive: HTTP, HTTP-mode CLI, and local CLI decisions match modulo timestamps",
                strip_times(cli_doc) == strip_times(http_doc) and strip_times(cli_local_doc) == strip_times(http_doc),
                json.dumps({"cli": cli_doc, "local_cli": cli_local_doc, "http": http_doc})[:1200],
            )

            mixed_request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": "strict",
                "demand": demand("mixed", 10),
                "candidates": [candidate("unknown"), candidate("fit")],
            }
            code, mixed = request_json(f"{base}/v1/preflight", "POST", mixed_request, token=READ_TOKEN)
            outcomes = [item.get("outcome") for item in mixed.get("candidates", [])]
            unknown_index = outcomes.index("UNKNOWN") if "UNKNOWN" in outcomes else -1
            available_index = outcomes.index("AVAILABLE") if "AVAILABLE" in outcomes else -1
            failures += not report(
                "positive: unknown-evidence candidate never ranks above known-feasible capacity",
                code == 200 and available_index == 0 and unknown_index > available_index,
                json.dumps({"status": code, "outcomes": outcomes, "body": mixed})[:900],
            )

            window_demand_path = tmp_path / "window-demand.json"
            window_demand_path.write_text(json.dumps(demand("windows", 10)), encoding="utf-8")
            window_request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": "strict",
                "demand": demand("windows", 10),
                "candidates": [candidate("windows")],
            }
            code, windows = request_json(f"{base}/v1/preflight", "POST", window_request, token=READ_TOKEN)
            first = (windows.get("candidates") or [{}])[0]
            blocking = json.dumps(first.get("constraints", [])) + json.dumps(first.get("reason_codes", []))
            failures += not report(
                "positive: demand exceeding one window but fitting another is CONSTRAINED "
                "and names blocking pool/window",
                code == 200
                and first.get("outcome") == "CONSTRAINED"
                and "PT5H" in blocking
                and ("resource_key" in json.dumps(first.get("resource", {})) or "pool" in blocking),
                json.dumps({"status": code, "body": windows})[:1200],
            )
            cli_window = run_cli(base, db_path, config_path, window_demand_path, windows_candidates)
            failures += not report(
                "positive: constrained/waiting capacity exits with distinct code 2",
                cli_window.returncode == 2,
                f"rc={cli_window.returncode} stdout={cli_window.stdout[-200:]} stderr={cli_window.stderr[-200:]}",
            )

            stale_request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": "strict",
                "demand": demand("stale", 10),
                "candidates": [candidate("stale")],
            }
            code, stale = request_json(f"{base}/v1/preflight", "POST", stale_request, token=READ_TOKEN)
            stale_first = (stale.get("candidates") or [{}])[0]
            failures += not report(
                "negative: stale evidence in strict mode is UNKNOWN, never AVAILABLE",
                code == 200
                and stale_first.get("outcome") == "UNKNOWN"
                and "capacity_evidence_stale" in stale_first.get("reason_codes", []),
                json.dumps({"status": code, "body": stale})[:1000],
            )
            stale_demand_path = tmp_path / "stale-demand.json"
            stale_demand_path.write_text(json.dumps(demand("stale", 10)), encoding="utf-8")
            cli_stale = run_cli(base, db_path, config_path, stale_demand_path, stale_candidates)
            failures += not report(
                "negative: strict UNKNOWN exits with distinct code 3",
                cli_stale.returncode == 3,
                f"rc={cli_stale.returncode} stdout={cli_stale.stdout[-200:]} stderr={cli_stale.stderr[-200:]}",
            )

            disabled_request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": "strict",
                "demand": demand("disabled", 10),
                "candidates": [candidate("disabled")],
            }
            code, disabled = request_json(f"{base}/v1/preflight", "POST", disabled_request, token=READ_TOKEN)
            disabled_first = (disabled.get("candidates") or [{}])[0]
            failures += not report(
                "negative: disabled seat is DISABLED even with fresh quota evidence",
                code == 200
                and disabled_first.get("outcome") == "DISABLED"
                and "seat_disabled" in disabled_first.get("reason_codes", []),
                json.dumps({"status": code, "body": disabled})[:1000],
            )

            bad = demand("bad-unit", 10)
            bad["requirements"]["effort"] = {"unit": "smoots", "amount": 10}
            bad["requirements"]["capacity"]["subscription"] = {"unit": "smoots", "amount": 10}
            bad_request = {"schema_version": "metewright.preflight-request.v1", "mode": "strict", "demand": bad}
            code, bad_body = request_json(f"{base}/v1/preflight", "POST", bad_request, token=READ_TOKEN)
            failures += not report(
                "negative: demand with out-of-scope unit is rejected with 422",
                code == 422 and bad_body.get("error") == "invalid_preflight_request",
                json.dumps({"status": code, "body": bad_body}),
            )
            bad_path = tmp_path / "bad-demand.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            cli_bad = run_cli(base, db_path, config_path, bad_path, fit_candidates)
            failures += not report(
                "negative: invalid demand exits with code 4",
                cli_bad.returncode == 4,
                f"rc={cli_bad.returncode} stderr={cli_bad.stderr[-300:]}",
            )

            missing_port = free_port()
            cli_down = run_cli(
                f"http://127.0.0.1:{missing_port}", db_path, config_path, positive_demand_path, fit_candidates
            )
            failures += not report(
                "negative: service transport failure exits with code 5",
                cli_down.returncode == 5,
                f"rc={cli_down.returncode} stderr={cli_down.stderr[-300:]}",
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)

    print(f"{'PASS' if failures == 0 else 'FAIL'} validate_preflight: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
