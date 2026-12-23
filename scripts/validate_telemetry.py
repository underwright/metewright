#!/usr/bin/env python3
"""Telemetry validator: logs + spans must make collect runs diagnosable.

Positive: a collect run emits structured stderr logs naming the probe, and
DEBUG level surfaces span-completion diagnostics.
Positive: `metewright serve` logs startup + per-request lines with
method/path/status/duration, and DEBUG surfaces http.request span completion.
Negative: a misconfigured probe emits WARNING lines carrying the error_class
and a failure_observation log — while a clean run emits no ERROR lines.
Stdout must stay pure JSON in every case.

The unhandled-exception path (500 + traceback log) is unit-covered by
tests/test_server_telemetry.py — it cannot be triggered from outside the
process.

Request log lines are emitted server-side *after* the response bytes reach
the client, so each serve leg settles briefly before terminate() — otherwise
SIGTERM can land in the microseconds between the client reading the response
and the server flushing its post-response INFO/DEBUG lines (~10% flake rate
measured without the settle on a loaded host).
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Settle window letting the server flush post-response log lines before SIGTERM.
LOG_SETTLE_SECONDS = 0.5


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args, timeout=30, env=None):
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=timeout, env=merged_env, check=False)


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "telemetry.db"

        ok_run = run(
            "collect",
            "--db",
            str(db),
            "--probe",
            "fixture",
            "--fixture-file",
            str(ROOT / "examples" / "observations" / "valid-quota-usage.json"),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
        )
        stdout_parses = False
        try:
            parsed = json.loads(ok_run.stdout)
            stdout_parses = parsed.get("probe") == "fixture"
        except json.JSONDecodeError:
            pass
        failures += not report(
            "positive: collect stdout stays pure JSON despite logging",
            ok_run.returncode == 0 and stdout_parses,
            (ok_run.stderr or "")[:200],
        )
        failures += not report(
            "positive: INFO log names the probe and its result",
            "metewright.collection" in ok_run.stderr and "fixture" in ok_run.stderr,
            (ok_run.stderr or "")[:200],
        )
        failures += not report(
            "negative: clean run emits no ERROR log lines",
            "\nERROR" not in f"\n{ok_run.stderr}" and "ERROR " not in ok_run.stderr,
            (ok_run.stderr or "")[:200],
        )

        debug_run = run(
            "collect",
            "--db",
            str(db),
            "--probe",
            "fixture",
            "--fixture-file",
            str(ROOT / "examples" / "observations" / "valid-quota-usage.json"),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            env={"MW_LOG_LEVEL": "DEBUG"},
        )
        failures += not report(
            "positive: DEBUG level surfaces span diagnostics",
            "span " in debug_run.stderr and "probe.collect" in debug_run.stderr,
            (debug_run.stderr or "")[:200],
        )

        bad = Path(tmp) / "bad.db"
        fail_run = run(
            "collect",
            "--db",
            str(bad),
            "--probe",
            "cursor-usage-probe",
            "--probe-bin",
            str(Path(tmp) / "no-such-binary"),
            "--provider",
            "cursor",
            "--account",
            "default",
            "--seat",
            "primary",
        )
        failures += not report(
            "positive: failing probe logs WARNING with error_class",
            "misconfigured" in fail_run.stderr and "WARNING" in fail_run.stderr,
            (fail_run.stderr or "")[:300],
        )
        failures += not report(
            "positive: failure_observation creation is logged",
            "failure" in fail_run.stderr.lower(),
            (fail_run.stderr or "")[:300],
        )

        # HTTP surface: startup + per-request telemetry in server stderr.
        serve_config = Path(tmp) / "config.json"
        serve_config.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}), encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        serve_db = Path(tmp) / "serve.db"
        server = subprocess.Popen(
            [
                *cli(),
                "serve",
                "--db",
                str(serve_db),
                "--config",
                str(serve_config),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ},
        )
        try:
            started = False
            for _ in range(50):
                if server.poll() is not None:
                    break
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=2)
                    started = True
                    break
                except OSError:
                    time.sleep(0.1)
            failures += not report("positive: serve starts for request telemetry", started)
            if started:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=5)
                urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/forecast", timeout=5)
                time.sleep(LOG_SETTLE_SECONDS)
        finally:
            server.terminate()
            _, serve_err = server.communicate(timeout=10)
        failures += not report(
            "positive: serve logs startup bind line",
            "metewright serving http://127.0.0.1" in serve_err,
            (serve_err or "")[:200],
        )
        failures += not report(
            "positive: per-request INFO lines carry method/path/status/duration",
            "GET /v1/status -> 200" in serve_err and "ms" in serve_err and "GET /v1/forecast -> 200" in serve_err,
            (serve_err or "")[:300],
        )

        server_debug = subprocess.Popen(
            [
                *cli(),
                "serve",
                "--db",
                str(serve_db),
                "--config",
                str(serve_config),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "MW_LOG_LEVEL": "DEBUG"},
        )
        try:
            for _ in range(50):
                if server_debug.poll() is not None:
                    break
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=2)
                    time.sleep(LOG_SETTLE_SECONDS)
                    break
                except OSError:
                    time.sleep(0.1)
        finally:
            server_debug.terminate()
            _, debug_err = server_debug.communicate(timeout=10)
        failures += not report(
            "positive: DEBUG surfaces http.request span completion with attrs",
            "span http.request ended" in debug_err and "http.status_code" in debug_err,
            (debug_err or "")[:300],
        )

    print()
    if failures:
        print(f"FAIL: {failures} telemetry validation case(s) failed")
        return 1
    print("PASS: all telemetry validation cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
