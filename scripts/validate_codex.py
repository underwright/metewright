#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "probes" / "codex" / "recorded-usage-response.json"
CANARY = "secret-canary-never-emit-123"

FAKE_CODEX = """#!__PYTHON__
import json
import os
import sys
import time

FIXTURE = json.loads(__FIXTURE__)
BEHAVIOR = os.environ.get("METEWRIGHT_FAKE_CODEX_BEHAVIOR", "ok")

if "--help" in sys.argv:
    print("Run the app server or related tooling")
    sys.exit(0)


def reply(request_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    print(json.dumps(message), flush=True)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        continue
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        continue
    if method == "initialize":
        reply(
            request_id,
            {
                "userAgent": "fake-codex/0.0.0",
                "codexHome": "/tmp/fake-codex",
                "platformFamily": "unix",
                "platformOs": "linux",
            },
        )
    elif method == "account/rateLimits/read":
        if BEHAVIOR == "auth":
            reply(request_id, error={"code": -32000, "message": "not logged in; Bearer __CANARY__"})
        elif BEHAVIOR == "method":
            reply(request_id, error={"code": -32601, "message": "method not found"})
        elif BEHAVIOR == "timeout":
            time.sleep(30)
        elif BEHAVIOR == "nowindows":
            reply(
                request_id,
                {
                    "ordinaryUsageAllowed": True,
                    "rateLimits": {"limitId": "codex", "primary": None, "secondary": None},
                },
            )
        elif BEHAVIOR == "blocked":
            reply(
                request_id,
                {
                    "ordinaryUsageAllowed": False,
                    "rateLimitsByLimitId": {
                        "codex": {
                            "limitId": "codex",
                            "primary": {
                                "usedPercent": 90,
                                "windowDurationMins": 300,
                                "resetsAt": 1796398323,
                            },
                            "secondary": None,
                            "rateLimitReachedType": "rate_limit_reached",
                        }
                    },
                },
            )
        elif BEHAVIOR == "blocked_credits":
            reply(
                request_id,
                {
                    "ordinaryUsageAllowed": False,
                    "rateLimitsByLimitId": {
                        "codex": {
                            "limitId": "codex",
                            "primary": {
                                "usedPercent": 90,
                                "windowDurationMins": 300,
                                "resetsAt": 1796398323,
                            },
                            "secondary": None,
                            "rateLimitReachedType": "workspace_owner_credits_depleted",
                        }
                    },
                },
            )
        elif BEHAVIOR == "malformed":
            reply(request_id, {"unexpected": True})
        else:
            reply(request_id, FIXTURE)
    else:
        reply(request_id, error={"code": -32601, "message": "method not found"})
"""


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args, timeout=20, env=None):
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=timeout, env=env, check=False)


def journal(db):
    result = run("journal", "--db", str(db))
    return json.loads(result.stdout) if result.returncode == 0 else []


def signal_entries(db, signal_type):
    return [entry["observation"] for entry in journal(db) if entry["observation"]["signal"]["type"] == signal_type]


def collect(db, *extra, env=None, timeout=20):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        "codex-appserver-probe",
        "--provider",
        "codex",
        "--account",
        "work",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "codex-cli",
        *extra,
        timeout=timeout,
        env=env,
    )


def write_fake_codex(directory: Path) -> Path:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    body = (
        FAKE_CODEX.replace("__PYTHON__", sys.executable)
        .replace("__FIXTURE__", repr(json.dumps(fixture)))
        .replace("__CANARY__", CANARY)
    )
    binary = directory / "codex"
    binary.write_text(body, encoding="utf-8")
    binary.chmod(0o755)
    return binary


def fake_env(behavior: str) -> dict:
    env = os.environ.copy()
    env["METEWRIGHT_FAKE_CODEX_BEHAVIOR"] = behavior
    return env


def quota_ok(db, expected_resets):
    quota = signal_entries(db, "quota_usage")
    used_by_kind = {item["signal"]["facts"]["limit_kind"]: item["signal"]["facts"]["used"] for item in quota}
    return (
        len(quota) == 2
        and {item["signal"]["window"]["duration"] for item in quota} == {"PT5H", "P7D"}
        and {item["signal"]["window"]["kind"] for item in quota} == {"rolling", "weekly"}
        and used_by_kind == {"five_hour": 42.0, "weekly": 50.0}
        and {item["signal"]["facts"]["plan_type"] for item in quota} == {"plus"}
        and {item["signal"]["facts"]["reset_at"] for item in quota} == expected_resets
        and all(item["provenance"] == {"kind": "probe", "source": "codex-appserver-probe"} for item in quota)
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        expected_resets = {"2026-12-04T15:32:03.000Z", "2026-12-10T09:13:21.000Z"}

        recorded_db = tmp_path / "recorded.db"
        recorded = collect(recorded_db, "--codex-recorded-response", str(FIXTURE))
        recorded_text = json.dumps(journal(recorded_db))
        failures += not report(
            "positive: recorded Codex response maps primary/secondary windows to quota observations",
            recorded.returncode == 0 and quota_ok(recorded_db, expected_resets),
            recorded.stderr,
        )
        failures += not report(
            "positive: recorded response does not persist credits balance or account identifiers",
            "balance" not in recorded_text and "accountId" not in recorded_text,
        )
        recorded_details = signal_entries(recorded_db, "account_details")
        failures += not report(
            "positive: credits flags and reset-credit availability are journaled as account_details",
            len(recorded_details) == 1
            and recorded_details[0]["signal"]["facts"]["credits.codex"]
            == {"has_credits": False, "unlimited": False}
            and recorded_details[0]["signal"]["facts"]["plan_type"] == "plus"
            and recorded_details[0]["signal"]["facts"]["ordinary_usage_allowed"] is True,
        )

        fallback_payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        fallback_payload.pop("rateLimitsByLimitId")
        fallback_file = tmp_path / "fallback.json"
        fallback_file.write_text(json.dumps(fallback_payload), encoding="utf-8")
        fallback_db = tmp_path / "fallback.db"
        fallback = collect(fallback_db, "--codex-recorded-response", str(fallback_file))
        failures += not report(
            "positive: single-bucket rateLimits fallback is supported when rateLimitsByLimitId is absent",
            fallback.returncode == 0 and quota_ok(fallback_db, expected_resets),
            fallback.stderr,
        )

        fake = write_fake_codex(tmp_path)
        live_db = tmp_path / "live.db"
        live = collect(live_db, "--codex-bin", str(fake), "--timeout", "5")
        failures += not report(
            "positive: fake app-server exercises the real stdio JSON-RPC handshake",
            live.returncode == 0 and quota_ok(live_db, expected_resets),
            live.stderr,
        )

        blocked_db = tmp_path / "blocked.db"
        blocked = collect(blocked_db, "--codex-bin", str(fake), env=fake_env("blocked"))
        blocked_failures = signal_entries(blocked_db, "failure_observation")
        blocked_ok = (
            blocked.returncode == 0
            and len(blocked_failures) == 1
            and blocked_failures[0]["signal"]["facts"]["class"] == "quota_exhausted"
            and blocked_failures[0]["signal"]["facts"]["reset_at"] == "2026-12-04T15:32:03.000Z"
            and not signal_entries(blocked_db, "quota_usage")
        )
        failures += not report(
            "positive: blocked ordinary usage becomes explicit exhausted evidence, not availability",
            blocked_ok,
            blocked.stderr,
        )

        credits_db = tmp_path / "credits.db"
        credits = collect(credits_db, "--codex-bin", str(fake), env=fake_env("blocked_credits"))
        credits_failures = signal_entries(credits_db, "failure_observation")
        credits_ok = (
            credits.returncode == 0
            and len(credits_failures) == 1
            and credits_failures[0]["signal"]["facts"]["class"] == "billing_or_credits"
        )
        failures += not report(
            "positive: depleted workspace credits are classified as billing, not quota exhaustion",
            credits_ok,
            credits.stderr,
        )

        auth_db = tmp_path / "auth.db"
        auth = collect(auth_db, "--codex-bin", str(fake), env=fake_env("auth"))
        auth_failures = signal_entries(auth_db, "failure_observation")
        auth_text = json.dumps(journal(auth_db))
        auth_ok = (
            auth.returncode != 0
            and len(auth_failures) == 1
            and auth_failures[0]["signal"]["facts"]["class"] == "auth_expired"
            and not signal_entries(auth_db, "quota_usage")
            and CANARY not in auth_text
        )
        failures += not report(
            "negative: not-logged-in app-server yields auth_expired without leaking the canary",
            auth_ok,
            auth.stderr,
        )

        method_db = tmp_path / "method.db"
        method = collect(method_db, "--codex-bin", str(fake), env=fake_env("method"))
        method_failures = signal_entries(method_db, "failure_observation")
        method_ok = (
            method.returncode != 0
            and len(method_failures) == 1
            and method_failures[0]["signal"]["facts"]["class"] == "misconfigured"
            and "upgrade" in method_failures[0]["signal"]["facts"]["redacted_excerpt"].lower()
        )
        failures += not report(
            "negative: unsupported account/rateLimits/read method is misconfiguration, not unknown success",
            method_ok,
            method.stderr,
        )

        no_windows_db = tmp_path / "no-windows.db"
        no_windows = collect(no_windows_db, "--codex-bin", str(fake), env=fake_env("nowindows"))
        states = signal_entries(no_windows_db, "seat_state")
        no_windows_ok = (
            no_windows.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"] == "unknown"
            and not signal_entries(no_windows_db, "quota_usage")
        )
        failures += not report(
            "negative: missing rate-limit windows yield explicit unknown, not fabricated availability",
            no_windows_ok,
            no_windows.stderr,
        )

        malformed_db = tmp_path / "malformed.db"
        malformed = collect(malformed_db, "--codex-bin", str(fake), env=fake_env("malformed"))
        malformed_failures = signal_entries(malformed_db, "failure_observation")
        malformed_ok = (
            malformed.returncode != 0
            and len(malformed_failures) == 1
            and malformed_failures[0]["signal"]["facts"]["class"] == "provider_error"
            and not signal_entries(malformed_db, "quota_usage")
        )
        failures += not report(
            "negative: malformed app-server response is provider_error, not quota_usage",
            malformed_ok,
            malformed.stderr,
        )

        timeout_db = tmp_path / "timeout.db"
        timed = collect(timeout_db, "--codex-bin", str(fake), "--timeout", "0.2", env=fake_env("timeout"))
        timeout_failures = signal_entries(timeout_db, "failure_observation")
        timeout_ok = (
            timed.returncode != 0
            and len(timeout_failures) == 1
            and timeout_failures[0]["signal"]["facts"]["class"] == "aborted_or_timeout"
            and not signal_entries(timeout_db, "quota_usage")
        )
        failures += not report(
            "negative: silent app-server timeout is aborted_or_timeout, not availability",
            timeout_ok,
            timed.stderr,
        )

        missing_db = tmp_path / "missing.db"
        missing = collect(missing_db, "--codex-bin", str(tmp_path / "does-not-exist"))
        missing_failures = signal_entries(missing_db, "failure_observation")
        missing_ok = (
            missing.returncode != 0
            and len(missing_failures) == 1
            and missing_failures[0]["signal"]["facts"]["class"] == "misconfigured"
        )
        failures += not report(
            "negative: missing Codex binary is misconfigured, not an empty success",
            missing_ok,
            missing.stderr,
        )

    if failures:
        print(f"FAIL: {failures} Codex validation case(s) failed")
        return 1
    print("PASS: all Codex validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
