#!/usr/bin/env python3
"""Post-deploy validator for the Devin seat-status probe (gh-125).

Exercises DevinUsageProbe end to end via `metewright collect`:
  positive — recorded GetUserStatus fixtures map to quota_usage windows and an
             explicit seat_state signal (daily/weekly percent windows, overage
             balance, plan metadata)
  negative — missing credentials, rejected key, 5xx/malformed/timeout, and a
             non-loopback URL override all fail closed (no fabricated quota)
  negative — the session token travels only inside the Connect-RPC request
             metadata and is never journaled or logged.

Requirements: the metewright console script on PATH or beside the running
python (the project .venv). No live network: "live" cases hit a loopback
Connect-RPC stub; fixtures simulate the provider response.
"""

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
FULL_FIXTURE = ROOT / "examples" / "probes" / "devin" / "recorded-user-status.json"
DAILY_ONLY_FIXTURE = ROOT / "examples" / "probes" / "devin" / "recorded-daily-only.json"
EXHAUSTED_FIXTURE = ROOT / "examples" / "probes" / "devin" / "recorded-exhausted.json"
CANARY = "secret-devin-token-canary-123"
DAILY_RESET = "2026-12-12T08:00:00.000Z"  # dailyQuotaResetAtUnix 1797062400
WEEKLY_RESET = "2026-12-13T08:00:00.000Z"  # weeklyQuotaResetAtUnix 1797148800


class DevinHandler(BaseHTTPRequestHandler):
    behavior = "ok"
    payload = json.loads(FULL_FIXTURE.read_text(encoding="utf-8"))
    api_key_seen = None
    connect_version = None

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            request = {}
        metadata = request.get("metadata") or {}
        type(self).api_key_seen = metadata.get("apiKey")
        type(self).connect_version = self.headers.get("Connect-Protocol-Version")
        behavior = type(self).behavior
        if behavior == "slow":
            time.sleep(30)
        if behavior == "auth":
            status, body = 401, b'{"code":"unauthenticated","message":"invalid api key"}'
        elif behavior == "rate":
            status, body = 429, b'{"code":"resource_exhausted","message":"rate limited"}'
        elif behavior == "error":
            status, body = 500, b'{"code":"internal","message":"boom"}'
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
    return [e["observation"] for e in journal(db) if e["observation"]["signal"]["type"] == signal_type]


def collect(db, *extra, env=None, timeout=20):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        "devin-usage-probe",
        "--provider",
        "devin",
        "--account",
        "default",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "devin-cli",
        *extra,
        timeout=timeout,
        env=env,
    )


def windows(db):
    return {o["signal"]["facts"]["limit_kind"]: o["signal"] for o in signal_entries(db, "quota_usage")}


def state_of(db):
    states = signal_entries(db, "seat_state")
    return states[0]["signal"]["facts"]["state"] if len(states) == 1 else None


def no_cred_env(tmp_path):
    """Env stripped of every credential source the probe could read."""
    env = os.environ.copy()
    for name in ("DEVIN_API_KEY",):
        env.pop(name, None)
    env["HOME"] = str(tmp_path / "empty-home")
    (tmp_path / "empty-home").mkdir(exist_ok=True)
    return env


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        full_db = tmp_path / "full.db"
        full = collect(full_db, "--devin-recorded-response", str(FULL_FIXTURE))
        w = windows(full_db)
        full_ok = (
            full.returncode == 0
            and w["daily"]["facts"]["used"] == 10.0
            and w["daily"]["facts"]["limit"] == 100.0
            and w["daily"]["window"] == {"kind": "daily", "duration": "P1D"}
            and w["daily"]["facts"]["reset_at"] == DAILY_RESET
            and w["weekly"]["facts"]["used"] == 60.0
            and w["weekly"]["window"] == {"kind": "weekly", "duration": "P1W"}
            and w["weekly"]["facts"]["reset_at"] == WEEKLY_RESET
            and w["overage_balance"]["unit"] == "usd"
            and abs(w["overage_balance"]["facts"]["limit"] - 964.22) < 0.01
            and w["daily"]["facts"]["plan_name"] == "Pro"
            and state_of(full_db) == "available"
        )
        failures += not report(
            "positive: recorded GetUserStatus maps daily+weekly percent windows, overage balance, seat_state",
            full_ok,
            full.stderr,
        )

        daily_db = tmp_path / "daily.db"
        daily = collect(daily_db, "--devin-recorded-response", str(DAILY_ONLY_FIXTURE))
        w = windows(daily_db)
        daily_ok = (
            daily.returncode == 0
            and set(w) == {"daily", "overage_balance", "unmetered"}
            and w["daily"]["facts"]["used"] == 10.0
            and abs(w["overage_balance"]["facts"]["limit"] - 0.0) < 0.001
            and w["overage_balance"]["facts"]["overage_balance_micros"] == "-98118"
        )
        failures += not report(
            "positive: missing weeklyQuotaRemainingPercent yields no fabricated weekly; negative overage clamps to 0",
            daily_ok,
            daily.stderr,
        )

        exhausted_db = tmp_path / "exhausted.db"
        exhausted = collect(exhausted_db, "--devin-recorded-response", str(EXHAUSTED_FIXTURE))
        exhausted_states = signal_entries(exhausted_db, "seat_state")
        unmetered_models = {
            o["signal"]["facts"].get("model")
            for o in signal_entries(exhausted_db, "quota_usage")
            if o["signal"]["facts"].get("unmetered")
        }
        exhausted_ok = (
            exhausted.returncode == 0
            # Metered bucket is dead but swe-2/swe-2.1 are unmetered — the
            # floor is `constrained` (usable for those models), not `exhausted`.
            and state_of(exhausted_db) == "constrained"
            and unmetered_models == {"swe-2", "swe-2.1"}
            and exhausted_states[0]["signal"]["facts"]["reset_at"] == DAILY_RESET
        )
        failures += not report(
            "negative: 0% daily remaining — seat floors at constrained (swe-2/swe-2.1 unmetered) with the window reset",
            exhausted_ok,
            exhausted.stderr,
        )

        hidden_payload = json.loads(DAILY_ONLY_FIXTURE.read_text(encoding="utf-8"))
        hidden_payload["userStatus"]["planStatus"]["planInfo"]["hideDailyQuota"] = True
        hidden_file = tmp_path / "hidden-daily.json"
        hidden_file.write_text(json.dumps(hidden_payload), encoding="utf-8")
        hidden_db = tmp_path / "hidden.db"
        hidden = collect(hidden_db, "--devin-recorded-response", str(hidden_file))
        w = windows(hidden_db)
        hidden_ok = (
            hidden.returncode == 0
            and "daily" not in w
            and w.get("weekly", {}).get("facts", {}).get("used") == 10.0
            and w["weekly"]["facts"]["reset_at"] == WEEKLY_RESET
        )
        failures += not report(
            "positive: hideDailyQuota folds the remaining value into the weekly row (provider convention)",
            hidden_ok,
            hidden.stderr,
        )

        FREE_FIXTURE = ROOT / "examples" / "probes" / "devin" / "recorded-free-tier.json"
        free_payload = json.loads(FREE_FIXTURE.read_text(encoding="utf-8"))
        free_reset_unix = int(time.time()) + 3600
        free_payload["userStatus"]["planStatus"]["dailyQuotaResetAtUnix"] = str(free_reset_unix)
        free_file = tmp_path / "free-tier.json"
        free_file.write_text(json.dumps(free_payload), encoding="utf-8")
        free_db = tmp_path / "free.db"
        free = collect(free_db, "--devin-recorded-response", str(free_file))
        w = windows(free_db)
        free_ok = (
            free.returncode == 0
            and w.get("daily", {}).get("facts", {}).get("used") == 65.0
            and "weekly" not in w
            and w["daily"]["facts"].get("plan_name") == "Free"
            and w["daily"]["facts"].get("pro") is False
            and 3500 <= (w["daily"]["facts"].get("reset_in_seconds") or -1) <= 3600
            and w.get("acu", {}).get("facts", {}).get("used") == 4.5
            and w["acu"]["facts"].get("limit") == 8.0
            and "credit_balance" not in w
            and state_of(free_db) in ("available", "constrained")
        )
        failures += not report(
            "positive: free-tier payload — measured reset cadence, ACU surface, weekly hidden, credit sentinel skipped",
            free_ok,
            free.stderr,
        )

        hourly_payload = json.loads(FULL_FIXTURE.read_text(encoding="utf-8"))
        hourly_reset_unix = int(time.time()) + 900
        hourly_payload["userStatus"]["planStatus"]["hourlyQuotaRemainingPercent"] = 80
        hourly_payload["userStatus"]["planStatus"]["hourlyQuotaResetAtUnix"] = str(hourly_reset_unix)
        hourly_file = tmp_path / "hourly.json"
        hourly_file.write_text(json.dumps(hourly_payload), encoding="utf-8")
        hourly_db = tmp_path / "hourly.db"
        hourly = collect(hourly_db, "--devin-recorded-response", str(hourly_file))
        w = windows(hourly_db)
        hourly_ok = (
            hourly.returncode == 0
            and w.get("hourly", {}).get("facts", {}).get("used") == 20.0
            and w["hourly"]["window"].get("duration") == "PT1H"
            and (w["hourly"]["facts"].get("reset_in_seconds") or 0) > 0
        )
        failures += not report(
            "positive: unknown <period>QuotaRemainingPercent fields map generically (hourly)",
            hourly_ok,
            hourly.stderr,
        )

        credit_payload = json.loads(FREE_FIXTURE.read_text(encoding="utf-8"))
        credit_payload["userStatus"]["planStatus"]["availablePromptCredits"] = 42.5
        credit_payload["userStatus"]["planStatus"]["usedPromptCredits"] = 7.5
        credit_file = tmp_path / "credits.json"
        credit_file.write_text(json.dumps(credit_payload), encoding="utf-8")
        credit_db = tmp_path / "credits.db"
        credit = collect(credit_db, "--devin-recorded-response", str(credit_file))
        w = windows(credit_db)
        credit_ok = (
            credit.returncode == 0
            and w.get("credit_balance", {}).get("facts", {}).get("limit") == 42.5
            and w["credit_balance"]["facts"].get("used_prompt_credits") == 7.5
            and w["credit_balance"]["unit"] == "credits"
        )
        failures += not report(
            "positive: real available credits become a credit_balance window",
            credit_ok,
            credit.stderr,
        )

        server = ThreadingHTTPServer(("127.0.0.1", 0), DevinHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        loopback = f"http://127.0.0.1:{server.server_address[1]}"

        creds = tmp_path / "credentials.toml"
        creds.write_text(f'windsurf_api_key = "{CANARY}"\napi_server_url = "{loopback}"\n', encoding="utf-8")

        live_db = tmp_path / "live.db"
        DevinHandler.behavior = "ok"
        live = collect(live_db, "--devin-credentials-path", str(creds))
        live_text = json.dumps(journal(live_db))
        failures += not report(
            "positive: credentials.toml key + api_server_url exercise the live Connect-RPC path",
            live.returncode == 0 and windows(live_db).get("daily", {}).get("facts", {}).get("used") == 10.0,
            live.stderr,
        )
        failures += not report(
            "negative: apiKey rides inside Connect metadata (v1), is echoed nowhere",
            DevinHandler.api_key_seen == CANARY
            and DevinHandler.connect_version == "1"
            and CANARY not in live_text
            and CANARY not in live.stdout
            and CANARY not in live.stderr,
            f"api_key_seen={DevinHandler.api_key_seen!r} connect={DevinHandler.connect_version!r}",
        )

        behavior_cases = (
            ("auth", "auth_expired"),
            ("rate", "rate_limited"),
            ("error", "provider_error"),
            ("malformed", "provider_error"),
        )
        for behavior, klass in behavior_cases:
            db = tmp_path / f"{behavior}.db"
            DevinHandler.behavior = behavior
            result = collect(db, "--devin-credentials-path", str(creds))
            obs = signal_entries(db, "failure_observation")
            failures += not report(
                f"negative: {behavior} response is {klass}, not availability",
                result.returncode != 0
                and len(obs) == 1
                and obs[0]["signal"]["facts"]["class"] == klass
                and not signal_entries(db, "quota_usage"),
                result.stderr,
            )

        timeout_db = tmp_path / "timeout.db"
        DevinHandler.behavior = "slow"
        timed = collect(timeout_db, "--devin-credentials-path", str(creds), "--timeout", "0.3", timeout=30)
        timeout_obs = signal_entries(timeout_db, "failure_observation")
        failures += not report(
            "negative: silent endpoint timeout is aborted_or_timeout",
            timed.returncode != 0
            and len(timeout_obs) == 1
            and timeout_obs[0]["signal"]["facts"]["class"] == "aborted_or_timeout"
            and not signal_entries(timeout_db, "quota_usage"),
            timed.stderr,
        )

        missing_db = tmp_path / "missing.db"
        missing = collect(missing_db, env=no_cred_env(tmp_path))
        missing_obs = signal_entries(missing_db, "failure_observation")
        failures += not report(
            "negative: no credentials anywhere is misconfigured, not an empty success",
            missing.returncode != 0
            and len(missing_obs) == 1
            and missing_obs[0]["signal"]["facts"]["class"] == "misconfigured"
            and not signal_entries(missing_db, "quota_usage"),
            missing.stderr,
        )

        remote_creds = tmp_path / "remote-credentials.toml"
        remote_creds.write_text(f'windsurf_api_key = "{CANARY}"\n', encoding="utf-8")
        override_db = tmp_path / "override.db"
        override = collect(
            override_db,
            "--devin-credentials-path",
            str(remote_creds),
            "--devin-api-server-url",
            "https://server.codeium.com",
        )
        override_obs = signal_entries(override_db, "failure_observation")
        failures += not report(
            "negative: credential-bearing api_server override cannot leave loopback",
            override.returncode != 0
            and len(override_obs) == 1
            and override_obs[0]["signal"]["facts"]["class"] == "misconfigured"
            and "loopback" in override_obs[0]["signal"]["facts"]["redacted_excerpt"].lower(),
            override.stderr,
        )

        no_status_file = tmp_path / "no-status.json"
        no_status_file.write_text(json.dumps({"planInfo": {"planName": "Pro"}}), encoding="utf-8")
        no_status_db = tmp_path / "no-status.db"
        no_status = collect(no_status_db, "--devin-recorded-response", str(no_status_file))
        no_status_obs = signal_entries(no_status_db, "failure_observation")
        failures += not report(
            "negative: response without userStatus is provider_error, not unknown success",
            no_status.returncode != 0
            and len(no_status_obs) == 1
            and no_status_obs[0]["signal"]["facts"]["class"] == "provider_error",
            no_status.stderr,
        )

        no_quota_file = tmp_path / "no-quota.json"
        no_quota_file.write_text(
            json.dumps({"userStatus": {"name": "U", "planStatus": {"planInfo": {"planName": "Free"}}}}),
            encoding="utf-8",
        )
        no_quota_db = tmp_path / "no-quota.db"
        no_quota = collect(no_quota_db, "--devin-recorded-response", str(no_quota_file))
        no_quota_states = signal_entries(no_quota_db, "seat_state")
        failures += not report(
            "negative: planStatus without quota fields is explicit unknown, never availability",
            no_quota.returncode == 0
            and len(no_quota_states) == 1
            and no_quota_states[0]["signal"]["facts"]["state"] == "unknown"
            and not signal_entries(no_quota_db, "quota_usage"),
            no_quota.stderr,
        )

        server.shutdown()

    if failures:
        print(f"FAIL: {failures} Devin probe validation case(s) failed")
        return 1
    print("PASS: all Devin probe validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
