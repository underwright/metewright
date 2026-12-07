#!/usr/bin/env python3
"""Error-path validator (gh-72): bad options must never crash the CLI.

Positive: a collect with a missing binary and a collect run over a config
whose probes are all misconfigured both exit non-zero with classified JSON
errors on stdout — not a Python traceback.
Negative: `metewright probes` (the gh-64 crash) and a collect whose probe
options are absent must not emit an unhandled traceback; any failure must be
a classified error_class on stdout.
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


def no_traceback(proc):
    return "Traceback (most recent call last)" not in proc.stderr


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "errors.db"

        # Case 1 (positive): probes listing works with zero options — the
        # gh-64 TypeError crash is gone.
        probes_run = run("probes", "--db", str(db))
        listed = False
        try:
            listed = isinstance(json.loads(probes_run.stdout), list)
        except json.JSONDecodeError:
            pass
        failures += not report(
            "probes listing emits JSON with no options",
            probes_run.returncode == 0 and listed and no_traceback(probes_run),
            f"rc={probes_run.returncode}",
        )

        # Case 2 (positive): collect against a missing binary returns a
        # classified error outcome, not a crash.
        missing = run(
            "collect",
            "--db",
            str(db),
            "--probe",
            "kilo-usage-probe",
            "--probe-bin",
            "/nonexistent/kilo",
            "--provider",
            "kilo",
            "--account",
            "x",
            "--seat",
            "y",
        )
        classified = False
        try:
            outcome = json.loads(missing.stdout)
            classified = outcome.get("status") == "error" and bool(outcome.get("error_class"))
        except json.JSONDecodeError:
            pass
        failures += not report(
            "missing binary yields classified error, not traceback",
            missing.returncode != 0 and classified and no_traceback(missing),
            f"rc={missing.returncode}",
        )

        # Case 3 (negative): a config whose probes carry no runnable options
        # produces classified per-probe errors — the run reports them, it does
        # not die with a traceback.
        cfg = Path(tmp) / "bad-config.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        {
                            "provider": "kilo",
                            "account": "a",
                            "seat": "s",
                            "probes": [{"name": "kilo-usage-probe", "options": {"probe_bin": "/nonexistent"}}],
                        }
                    ],
                }
            )
        )
        bad = run("collect", "--db", str(db), "--from-config", "--config", str(cfg))
        try:
            results = json.loads(bad.stdout)
            if isinstance(results, dict):
                results = [results]
            all_classified = bool(results) and all(r.get("error_class") for r in results)
        except json.JSONDecodeError:
            all_classified = False
        failures += not report(
            "config collect with unrunnable probes stays classified",
            bad.returncode != 0 and all_classified and no_traceback(bad),
            f"rc={bad.returncode}",
        )

        # Case 4 (negative): boundary unit tests still hold — the contract
        # suite must pass.
        contract = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/test_error_paths.py", "-x", "-q"],
            text=True,
            capture_output=True,
            timeout=300,
            cwd=ROOT,
            check=False,
        )
        failures += not report(
            "probe-boundary contract tests",
            contract.returncode == 0,
            (contract.stdout.strip().splitlines() or [""])[-1][:80],
        )

    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
