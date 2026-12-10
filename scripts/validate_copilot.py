#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FINITE_FIXTURE = ROOT / "examples" / "probes" / "copilot" / "recorded-usage-response.json"
UNLIMITED_FIXTURE = ROOT / "examples" / "probes" / "copilot" / "recorded-unlimited-response.json"
CANARY = "secret-copilot-token-canary-123"
RESET = "2027-01-01T00:00:00.000Z"


class CopilotHandler(BaseHTTPRequestHandler):
    behavior = "ok"
    payload = json.loads(FINITE_FIXTURE.read_text(encoding="utf-8"))
    authorization = None

    def do_GET(self):
        type(self).authorization = self.headers.get("Authorization")
        behavior = type(self).behavior
        if behavior == "slow":
            time.sleep(30)
        if behavior == "auth":
            status, body = 401, b'{"message":"Bad credentials"}'
        elif behavior == "rate":
            status, body = 429, b'{"message":"API rate limit exceeded"}'
        elif behavior == "error":
            status, body = 500, b'{"message":"internal error"}'
        elif behavior == "malformed":
            status, body = 200, b"not json"
        else:
            status, body = 200, json.dumps(type(self).payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        return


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
        "copilot-internal-user-probe",
        "--provider",
        "github-copilot",
        "--account",
        "work",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "copilot-cli",
        *extra,
        timeout=timeout,
        env=env,
    )


def copy_env():
    return os.environ.copy()


def token_env(token=CANARY):
    env = copy_env()
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(name, None)
    env["COPILOT_GITHUB_TOKEN"] = token
    return env


def no_token_env(tmp_path):
    env = copy_env()
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(name, None)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(exist_ok=True)
    env["PATH"] = str(empty_bin)
    return env


def finite_ok(db):
    quota = signal_entries(db, "quota_usage")
    used = {item["signal"]["facts"]["limit_kind"]: item["signal"]["facts"]["used"] for item in quota}
    return (
        len(quota) == 3
        and {item["signal"]["window"]["kind"] for item in quota} == {"monthly"}
        and {item["signal"]["window"]["duration"] for item in quota} == {"P1M"}
        and used == {"chat": 75.0, "completions": 50.0, "premium_interactions": 90.0}
        and {item["signal"]["facts"]["reset_at"] for item in quota} == {RESET}
        and {item["signal"]["facts"]["plan_type"] for item in quota} == {"business"}
        and {item["signal"]["facts"]["access_type_sku"] for item in quota} == {"copilot_for_business_seat_quota"}
        and all(item["provenance"] == {"kind": "probe", "source": "copilot-internal-user-probe"} for item in quota)
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        recorded_db = tmp_path / "recorded.db"
        recorded = collect(recorded_db, "--copilot-recorded-response", str(FINITE_FIXTURE))
        failures += not report(
            "positive: recorded Copilot response maps finite snapshots to monthly quota observations",
            recorded.returncode == 0 and finite_ok(recorded_db),
            recorded.stderr,
        )

        unlimited_db = tmp_path / "unlimited.db"
        unlimited = collect(unlimited_db, "--copilot-recorded-response", str(UNLIMITED_FIXTURE))
        states = signal_entries(unlimited_db, "seat_state")
        unlimited_ok = (
            unlimited.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"] == "available"
            and states[0]["signal"]["facts"]["reset_at"] == RESET
            and set(states[0]["signal"]["facts"]["limit_kinds"]) == {"chat", "completions", "premium_interactions"}
            and not signal_entries(unlimited_db, "quota_usage")
        )
        failures += not report(
            "positive: unlimited Copilot snapshots become explicit available seat state, not fake 100% windows",
            unlimited_ok,
            unlimited.stderr,
        )

        skipped_payload = json.loads(FINITE_FIXTURE.read_text(encoding="utf-8"))
        skipped_payload["quota_snapshots"]["premium_interactions"]["has_quota"] = False
        skipped_file = tmp_path / "skipped.json"
        skipped_file.write_text(json.dumps(skipped_payload), encoding="utf-8")
        skipped_db = tmp_path / "skipped.db"
        skipped = collect(skipped_db, "--copilot-recorded-response", str(skipped_file))
        skipped_kinds = {item["signal"]["facts"]["limit_kind"] for item in signal_entries(skipped_db, "quota_usage")}
        skipped_ok = skipped.returncode == 0 and skipped_kinds == {"chat", "completions", "premium_interactions"}
        failures += not report(
            "positive: has_quota false does not suppress a quota-bearing snapshot (individual plans report this way)",
            skipped_ok,
            skipped.stderr,
        )

        not_quota_payload = json.loads(FINITE_FIXTURE.read_text(encoding="utf-8"))
        not_quota_snap = not_quota_payload["quota_snapshots"]["premium_interactions"]
        not_quota_snap["has_quota"] = False
        for key in ("entitlement", "quota_remaining", "remaining", "percent_remaining"):
            not_quota_snap.pop(key, None)
        not_quota_file = tmp_path / "not-quota.json"
        not_quota_file.write_text(json.dumps(not_quota_payload), encoding="utf-8")
        not_quota_db = tmp_path / "not-quota.db"
        not_quota = collect(not_quota_db, "--copilot-recorded-response", str(not_quota_file))
        not_quota_kinds = {
            item["signal"]["facts"]["limit_kind"] for item in signal_entries(not_quota_db, "quota_usage")
        }
        not_quota_ok = not_quota.returncode == 0 and not_quota_kinds == {"chat", "completions"}
        failures += not report(
            "negative: has_quota false with no quota-bearing fields is skipped",
            not_quota_ok,
            not_quota.stderr,
        )

        per_snapshot_payload = json.loads(FINITE_FIXTURE.read_text(encoding="utf-8"))
        per_snapshot_payload["quota_snapshots"]["chat"]["quota_reset_at"] = 1798675200
        per_snapshot_file = tmp_path / "per-snapshot.json"
        per_snapshot_file.write_text(json.dumps(per_snapshot_payload), encoding="utf-8")
        per_snapshot_db = tmp_path / "per-snapshot.db"
        per_snapshot = collect(per_snapshot_db, "--copilot-recorded-response", str(per_snapshot_file))
        reset_by_kind = {
            item["signal"]["facts"]["limit_kind"]: item["signal"]["facts"]["reset_at"]
            for item in signal_entries(per_snapshot_db, "quota_usage")
        }
        per_snapshot_ok = (
            per_snapshot.returncode == 0
            and reset_by_kind["chat"] == "2026-12-31T00:00:00.000Z"
            and reset_by_kind["completions"] == RESET
        )
        failures += not report(
            "positive: per-snapshot quota_reset_at overrides the top-level reset date",
            per_snapshot_ok,
            per_snapshot.stderr,
        )

        contradictory_payload = {
            "quota_snapshots": {"chat": {"has_quota": False, "unlimited": True, "percent_remaining": 100.0}}
        }
        contradictory_file = tmp_path / "contradictory.json"
        contradictory_file.write_text(json.dumps(contradictory_payload), encoding="utf-8")
        contradictory_db = tmp_path / "contradictory.db"
        contradictory = collect(contradictory_db, "--copilot-recorded-response", str(contradictory_file))
        contradictory_states = signal_entries(contradictory_db, "seat_state")
        contradictory_ok = (
            contradictory.returncode == 0
            and len(contradictory_states) == 1
            and contradictory_states[0]["signal"]["facts"]["state"] == "unknown"
            and not signal_entries(contradictory_db, "quota_usage")
        )
        failures += not report(
            "negative: has_quota false is never promoted to available by an unlimited flag",
            contradictory_ok,
            contradictory.stderr,
        )

        no_usable_payload = {"quota_snapshots": {"chat": {"has_quota": False, "unlimited": False}}}
        no_usable_file = tmp_path / "no-usable.json"
        no_usable_file.write_text(json.dumps(no_usable_payload), encoding="utf-8")
        no_usable_db = tmp_path / "no-usable.db"
        no_usable = collect(no_usable_db, "--copilot-recorded-response", str(no_usable_file))
        no_usable_states = signal_entries(no_usable_db, "seat_state")
        no_usable_ok = (
            no_usable.returncode == 0
            and len(no_usable_states) == 1
            and no_usable_states[0]["signal"]["facts"]["state"] == "unknown"
            and not signal_entries(no_usable_db, "quota_usage")
        )
        failures += not report(
            "negative: response without usable snapshots is explicit unknown, not availability",
            no_usable_ok,
            no_usable.stderr,
        )

        server = ThreadingHTTPServer(("127.0.0.1", 0), CopilotHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/copilot_internal/user"

        live_db = tmp_path / "live.db"
        CopilotHandler.behavior = "ok"
        live = collect(live_db, "--copilot-user-url", url, env=token_env())
        live_text = json.dumps(journal(live_db))
        failures += not report(
            "positive: loopback endpoint exercises the live token path end to end",
            live.returncode == 0 and finite_ok(live_db),
            live.stderr,
        )
        failures += not report(
            "negative: the token is sent only in the authorization header and is never persisted",
            CopilotHandler.authorization == f"token {CANARY}"
            and CANARY not in live_text
            and CANARY not in live.stdout
            and CANARY not in live.stderr,
        )

        auth_db = tmp_path / "auth.db"
        CopilotHandler.behavior = "auth"
        auth = collect(auth_db, "--copilot-user-url", url, env=token_env())
        auth_failures = signal_entries(auth_db, "failure_observation")
        auth_ok = (
            auth.returncode != 0
            and len(auth_failures) == 1
            and auth_failures[0]["signal"]["facts"]["class"] == "auth_expired"
            and not signal_entries(auth_db, "quota_usage")
        )
        failures += not report(
            "negative: rejected GitHub token yields auth_expired, not availability",
            auth_ok,
            auth.stderr,
        )

        rate_db = tmp_path / "rate.db"
        CopilotHandler.behavior = "rate"
        rate = collect(rate_db, "--copilot-user-url", url, env=token_env())
        rate_failures = signal_entries(rate_db, "failure_observation")
        rate_ok = (
            rate.returncode != 0
            and len(rate_failures) == 1
            and rate_failures[0]["signal"]["facts"]["class"] == "rate_limited"
            and not signal_entries(rate_db, "quota_usage")
        )
        failures += not report(
            "negative: HTTP 429 is rate_limited, not an empty success",
            rate_ok,
            rate.stderr,
        )

        error_db = tmp_path / "error.db"
        CopilotHandler.behavior = "error"
        error = collect(error_db, "--copilot-user-url", url, env=token_env())
        error_failures = signal_entries(error_db, "failure_observation")
        error_ok = (
            error.returncode != 0
            and len(error_failures) == 1
            and error_failures[0]["signal"]["facts"]["class"] == "provider_error"
            and not signal_entries(error_db, "quota_usage")
        )
        failures += not report(
            "negative: HTTP 500 is provider_error, not availability",
            error_ok,
            error.stderr,
        )

        malformed_db = tmp_path / "malformed.db"
        CopilotHandler.behavior = "malformed"
        malformed = collect(malformed_db, "--copilot-user-url", url, env=token_env())
        malformed_failures = signal_entries(malformed_db, "failure_observation")
        malformed_ok = (
            malformed.returncode != 0
            and len(malformed_failures) == 1
            and malformed_failures[0]["signal"]["facts"]["class"] == "provider_error"
            and not signal_entries(malformed_db, "quota_usage")
        )
        failures += not report(
            "negative: malformed JSON is provider_error, not quota_usage",
            malformed_ok,
            malformed.stderr,
        )

        timeout_db = tmp_path / "timeout.db"
        CopilotHandler.behavior = "slow"
        timed = collect(timeout_db, "--copilot-user-url", url, "--timeout", "0.3", env=token_env())
        timeout_failures = signal_entries(timeout_db, "failure_observation")
        timeout_ok = (
            timed.returncode != 0
            and len(timeout_failures) == 1
            and timeout_failures[0]["signal"]["facts"]["class"] == "aborted_or_timeout"
            and not signal_entries(timeout_db, "quota_usage")
        )
        failures += not report(
            "negative: silent endpoint timeout is aborted_or_timeout, not availability",
            timeout_ok,
            timed.stderr,
        )

        missing_db = tmp_path / "missing.db"
        missing = collect(missing_db, env=no_token_env(tmp_path))
        missing_failures = signal_entries(missing_db, "failure_observation")
        missing_ok = (
            missing.returncode != 0
            and len(missing_failures) == 1
            and missing_failures[0]["signal"]["facts"]["class"] == "misconfigured"
            and not signal_entries(missing_db, "quota_usage")
        )
        failures += not report(
            "negative: missing GitHub token is misconfigured, not an empty success",
            missing_ok,
            missing.stderr,
        )

        explicit_db = tmp_path / "explicit-env.db"
        explicit = collect(
            explicit_db,
            "--copilot-token-env",
            "METEWRIGHT_MISSING_COPILOT_TOKEN",
            env=no_token_env(tmp_path),
        )
        explicit_failures = signal_entries(explicit_db, "failure_observation")
        explicit_ok = (
            explicit.returncode != 0
            and len(explicit_failures) == 1
            and explicit_failures[0]["signal"]["facts"]["class"] == "misconfigured"
            and "METEWRIGHT_MISSING_COPILOT_TOKEN" in explicit_failures[0]["signal"]["facts"]["redacted_excerpt"]
        )
        failures += not report(
            "negative: a named token environment variable that is unset is reported clearly",
            explicit_ok,
            explicit.stderr,
        )

        override_db = tmp_path / "override.db"
        override = collect(
            override_db,
            "--copilot-user-url",
            "https://api.github.com/copilot_internal/user",
            env=token_env(),
        )
        override_failures = signal_entries(override_db, "failure_observation")
        override_ok = (
            override.returncode != 0
            and len(override_failures) == 1
            and override_failures[0]["signal"]["facts"]["class"] == "misconfigured"
            and "loopback" in override_failures[0]["signal"]["facts"]["redacted_excerpt"].lower()
        )
        failures += not report(
            "negative: credential-bearing endpoint override cannot leave loopback",
            override_ok,
            override.stderr,
        )

        no_snapshots_db = tmp_path / "no-snapshots.db"
        no_snapshots_file = tmp_path / "no-snapshots.json"
        no_snapshots_file.write_text(json.dumps({"copilot_plan": "business"}), encoding="utf-8")
        no_snapshots = collect(no_snapshots_db, "--copilot-recorded-response", str(no_snapshots_file))
        no_snapshots_failures = signal_entries(no_snapshots_db, "failure_observation")
        no_snapshots_ok = (
            no_snapshots.returncode != 0
            and len(no_snapshots_failures) == 1
            and no_snapshots_failures[0]["signal"]["facts"]["class"] == "provider_error"
        )
        failures += not report(
            "negative: response without quota_snapshots is provider_error, not unknown success",
            no_snapshots_ok,
            no_snapshots.stderr,
        )

        server.shutdown()

    if failures:
        print(f"FAIL: {failures} Copilot validation case(s) failed")
        return 1
    print("PASS: all Copilot validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
