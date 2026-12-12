#!/usr/bin/env python3
import json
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


def run_cli(*args, timeout=15):
    return subprocess.run([*cli_command(), *args], text=True, capture_output=True, timeout=timeout, check=False)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def stale_observation(now):
    observed = now - timedelta(hours=2)
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-mvp-stale-seat",
        "idempotency_key": "mvp-e2e/stale-seat/quota",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "stale-seat",
            "observer": {"node": "minipc", "harness": "claude-code"},
        },
        "provenance": {"kind": "probe", "source": "mvp-e2e-stale-fixture"},
        "observed_at": iso(observed),
        "stale_after": iso(observed + timedelta(minutes=30)),
        "signal": {
            "type": "quota_usage",
            "unit": "percent",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 10.0, "limit": 100.0, "reset_at": iso(now + timedelta(hours=1))},
        },
    }


def dynamic_claude_fixture(destination, now):
    payload = json.loads((ROOT / "examples" / "probes" / "claude" / "recorded-usage-response.json").read_text())
    session_reset = iso(now + timedelta(minutes=90))
    weekly_reset = iso(now + timedelta(days=4))
    for key, reset in [("five_hour", session_reset), ("seven_day", weekly_reset)]:
        if isinstance(payload.get(key), dict):
            payload[key]["resets_at"] = reset
    for item in payload.get("limits", []):
        if item.get("kind") == "session":
            item["resets_at"] = session_reset
        elif item.get("kind") in {"weekly_all", "weekly_scoped"}:
            item["resets_at"] = weekly_reset
    destination.write_text(json.dumps(payload), encoding="utf-8")
    return session_reset, weekly_reset


def availability_cli(db, config_path, seat):
    # --config is explicit: without it the CLI falls back to ~/.metewright/
    # config.json, so on a host that has a real monitor config the seat set
    # gains foreign accounts and availability calls go "ambiguous".
    return run_cli(
        "availability", "--db", str(db), "--config", str(config_path), "--provider", "claude", "--seat", seat
    )


def availability_assertions(body, expected_state):
    snapshot = body.get("snapshot", {})
    return (
        body.get("schema_version") == "metewright.availability.v1"
        and snapshot.get("state", {}).get("value") == expected_state
        and "freshness" in body
    )


def main():
    failures = 0
    runbook_path = ROOT / "docs" / "mvp-validation-runbook.md"
    runbook = runbook_path.read_text(encoding="utf-8") if runbook_path.is_file() else ""
    runbook_ok = all(
        phrase in runbook
        for phrase in [
            "claude-code-usage-probe",
            "python scripts/validate_mvp_e2e.py",
            "live-credential-dependent",
            "replayable fixture",
            "metewright availability",
            "/v1/availability",
        ]
    )
    failures += not report("positive: operator runbook documents live and replayable MVP validation", runbook_ok)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db = tmp_path / "mvp.db"
        config = {
            "schema_version": "metewright.config.v1",
            "seats": [
                {
                    "provider": "claude",
                    "account": "work",
                    "seat": seat,
                    "capabilities": {"context_tokens": 200000, "model_tier": "heavy", "features": ["tools"]},
                }
                for seat in ["primary", "exhausted-seat", "reset-seat", "stale-seat"]
            ],
        }
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        fixture_path = tmp_path / "claude-usage-response.json"
        session_reset, _weekly_reset = dynamic_claude_fixture(fixture_path, now)

        collect = run_cli(
            "collect",
            "--db",
            str(db),
            "--config",
            str(config_path),
            "--probe",
            "claude-code-usage-probe",
            "--claude-recorded-response",
            str(fixture_path),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--node",
            "minipc",
            "--harness",
            "claude-code",
            "--stale-seconds",
            "3600",
        )
        collect_ok = collect.returncode == 0
        if collect_ok:
            summary = json.loads(collect.stdout)
            collect_ok = (
                summary["status"] == "ok"
                and summary["detail"] == "recorded-response"
                and summary["observations_seen"] == 5
                and len(summary["ingest_outcomes"]) == 6
                and all(item["accepted"] for item in summary["ingest_outcomes"])
            )
        failures += not report(
            "positive: replayable Claude Code collection emits and journals three quota windows plus seat state and account details",
            collect_ok,
            collect.stderr or collect.stdout,
        )

        journal = run_cli("journal", "--db", str(db))
        journal_entries = json.loads(journal.stdout) if journal.returncode == 0 else []
        signal_types = [entry["observation"]["signal"]["type"] for entry in journal_entries]
        journal_ok = (
            journal.returncode == 0
            and signal_types.count("quota_usage") == 3
            and signal_types.count("seat_state") == 1
            and signal_types.count("account_details") == 1
            and signal_types.count("collector_health") == 1
        )
        failures += not report(
            "positive: append-only journal contains collected facts plus collector health", journal_ok, journal.stderr
        )

        cli_availability = availability_cli(db, config_path, "primary")
        cli_ok = cli_availability.returncode == 0
        cli_body = json.loads(cli_availability.stdout) if cli_ok else {}
        if cli_ok:
            snapshot = cli_body["snapshot"]
            cli_ok = (
                availability_assertions(cli_body, "available")
                and cli_body["freshness"]["fresh"] is True
                and cli_body["freshness"]["stale"] is False
                and snapshot["state"]["provenance"]["kind"] == "probe"
                and snapshot["state"]["provenance"]["source"] == "claude-code-usage-probe"
                and snapshot["identity"]["topology"][0]["node"] == "minipc"
                and snapshot["identity"]["topology"][0]["harness"] == "claude-code"
                and len(snapshot["signals"]) == 4
                and sum(1 for s in snapshot["signals"] if s["type"] == "seat_state") == 1
                and snapshot["reset_at"]["value"] == session_reset
            )
        failures += not report(
            "positive: CLI availability answers fresh supported-seat state with provenance",
            cli_ok,
            cli_availability.stderr or cli_availability.stdout,
        )

        status = run_cli("status", "--db", str(db), "--config", str(config_path))
        status_ok = status.returncode == 0
        if status_ok:
            seats = {seat["identity"]["seat"]: seat for seat in json.loads(status.stdout)["seats"]}
            primary = seats.get("primary", {})
            status_ok = (
                primary.get("state") == "available"
                and primary.get("provenance", {}).get("source") == "claude-code-usage-probe"
                and primary.get("freshness", {}).get("fresh") is True
            )
        failures += not report(
            "positive: CLI fleet status exposes the same derived availability", status_ok, status.stderr
        )

        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(db),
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
            started = False
            for _ in range(50):
                if server.poll() is not None:
                    break
                try:
                    code, _ = request_json(base + "/v1/status")
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            failures += not report("positive: MVP HTTP service starts with collected journal", started)

            query = urllib.parse.urlencode({"provider": "claude", "seat": "primary"})
            api = request_json(base + "/v1/availability?" + query)
            api_ok = api[0] == 200
            if api_ok:
                api_ok = (
                    availability_assertions(api[1], "available")
                    and api[1]["freshness"]["fresh"] is True
                    and api[1]["snapshot"]["state"]["provenance"]["source"] == "claude-code-usage-probe"
                    and len(api[1]["snapshot"]["signals"]) == 4
                    and sum(1 for s in api[1]["snapshot"]["signals"] if s["type"] == "seat_state") == 1
                    and api[1]["snapshot"]["reset_at"]["value"] == session_reset
                )
            failures += not report("positive: HTTP availability answers the same fresh seat state", api_ok, str(api))
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

        future_reset = iso(now + timedelta(hours=2))
        attest = run_cli(
            "attest",
            "--db",
            str(db),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "exhausted-seat",
            "--state",
            "exhausted",
            "--reset-at",
            future_reset,
        )
        exhausted = availability_cli(db, config_path, "exhausted-seat")
        exhausted_ok = attest.returncode == 0 and exhausted.returncode == 0
        if exhausted_ok:
            body = json.loads(exhausted.stdout)
            exhausted_ok = (
                availability_assertions(body, "exhausted")
                and body["snapshot"]["reset_at"]["value"] == future_reset
                and body["snapshot"]["state"]["provenance"]["kind"] == "manual"
                and body["freshness"]["fresh"] is True
            )
        failures += not report(
            "positive: manual exhaustion attestation flows to a fresh reset-aware availability answer",
            exhausted_ok,
            attest.stderr + exhausted.stderr,
        )

        past_reset = iso(now - timedelta(hours=1))
        reset_attest = run_cli(
            "attest",
            "--db",
            str(db),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "reset-seat",
            "--state",
            "exhausted",
            "--reset-at",
            past_reset,
        )
        reset_result = availability_cli(db, config_path, "reset-seat")
        reset_ok = reset_attest.returncode == 0 and reset_result.returncode == 0
        if reset_ok:
            body = json.loads(reset_result.stdout)
            reset_ok = availability_assertions(body, "unknown") and body["snapshot"]["reset_at"]["value"] is None
        failures += not report(
            "negative: passed reset does not fabricate availability after exhaustion evidence",
            reset_ok,
            reset_attest.stderr + reset_result.stderr + reset_result.stdout,
        )

        stale_path = tmp_path / "stale-observation.json"
        stale_path.write_text(json.dumps(stale_observation(now)), encoding="utf-8")
        stale_ingest = run_cli("ingest", "--db", str(db), str(stale_path))
        stale_result = availability_cli(db, config_path, "stale-seat")
        stale_ok = stale_ingest.returncode == 0 and stale_result.returncode == 0
        if stale_ok:
            body = json.loads(stale_result.stdout)
            stale_ok = (
                availability_assertions(body, "unknown")
                and body["freshness"]["fresh"] is False
                and body["freshness"]["stale"] is True
                and body["freshness"]["evidence_count"] == 1
            )
        failures += not report(
            "negative: stale evidence is visible but not presented as fresh availability",
            stale_ok,
            stale_ingest.stderr + stale_result.stderr + stale_result.stdout,
        )

        absent = availability_cli(db, config_path, "absent-seat")
        absent_ok = absent.returncode == 0
        if absent_ok:
            body = json.loads(absent.stdout)
            absent_ok = (
                availability_assertions(body, "unknown")
                and body["freshness"]["fresh"] is False
                and body["freshness"]["evidence_count"] == 0
            )
        failures += not report(
            "negative: absent evidence yields explicit unknown rather than availability",
            absent_ok,
            absent.stderr + absent.stdout,
        )

        malformed = run_cli(
            "ingest",
            "--db",
            str(db),
            str(ROOT / "examples" / "observations" / "invalid-missing-provenance.json"),
        )
        failures += not report(
            "negative: malformed observation is rejected by the MVP ingest path",
            malformed.returncode != 0 and "FAIL" in malformed.stderr,
            malformed.stderr,
        )
        unsupported = run_cli(
            "ingest",
            "--db",
            str(db),
            str(ROOT / "examples" / "observations" / "invalid-failure-class.json"),
        )
        failures += not report(
            "negative: unsupported failure taxonomy value is rejected",
            unsupported.returncode != 0 and "FAIL" in unsupported.stderr,
            unsupported.stderr,
        )

    if failures:
        print(f"FAIL: {failures} MVP end-to-end validation case(s) failed")
        return 1
    print("PASS: all MVP end-to-end validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
