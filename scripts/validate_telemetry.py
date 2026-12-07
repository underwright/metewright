#!/usr/bin/env python3
"""Telemetry validator: logs + spans must make collect runs diagnosable.

Positive: a collect run emits structured stderr logs naming the probe, and
DEBUG level surfaces span-completion diagnostics.
Negative: a misconfigured probe emits WARNING lines carrying the error_class
and a failure_observation log — while a clean run emits no ERROR lines.
Stdout must stay pure JSON in every case.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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
            "metewright.cli" in ok_run.stderr and "fixture" in ok_run.stderr,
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

    print()
    if failures:
        print(f"FAIL: {failures} telemetry validation case(s) failed")
        return 1
    print("PASS: all telemetry validation cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
