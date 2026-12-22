#!/usr/bin/env python3
"""Service-mode validator (gh-68): monitor must run unattended, drain, and backoff.

Positive: monitor --iterations 2 --interval-seconds 1 over a config mixing one
good and one failing probe completes both cycles, the failing probe does not
block the good one, and the health file records it; SIGTERM mid-cycle drains
the in-flight probe and exits promptly.
Negative/bootstrap: a config with zero valid probes does not fabricate work;
monitor idles with an explicit health signal (`configured_tasks: 0`) so a
dashboard-written config can be picked up without a manual service restart.
"""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "observations" / "valid-quota-usage.json"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def make_config(path, good_probe=True, bad_probe=True):
    seats = []
    if good_probe:
        seats.append(
            {
                "provider": "fixture",
                "account": "a",
                "seat": "s",
                "probes": [{"name": "fixture", "options": {"fixture_file": str(FIXTURE)}}],
            }
        )
    if bad_probe:
        seats.append(
            {
                "provider": "kilo",
                "account": "a",
                "seat": "s",
                "probes": [{"name": "kilo-usage-probe", "options": {"probe_bin": "/nonexistent/kilo"}}],
            }
        )
    path.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": seats}))


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        db = tmp / "svc.db"
        cfg = tmp / "config.json"
        health = tmp / "health.json"
        make_config(cfg)

        # Case 1 (positive): two cycles complete; a failing probe does not
        # block the good one; health file is written each cycle.
        proc = subprocess.run(
            [
                *cli(),
                "monitor",
                "--db",
                str(db),
                "--config",
                str(cfg),
                "--iterations",
                "2",
                "--interval-seconds",
                "1",
                "--health-file",
                str(health),
                "--collect-only",
            ],
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        try:
            cycle = json.loads(proc.stdout)
            fixture_ok = any(r["probe"] == "fixture" and r["status"] == "ok" for r in cycle)
            kilo_err = any(r["probe"] == "kilo-usage-probe" and r["status"] == "error" for r in cycle)
        except json.JSONDecodeError:
            fixture_ok = kilo_err = False
        doc = json.loads(health.read_text()) if health.is_file() else {}
        failures += not report(
            "cycles complete; failing probe doesn't block; health file written",
            proc.returncode == 2 and fixture_ok and kilo_err and doc.get("cycles") == 2,
            f"rc={proc.returncode} health={doc.get('cycles')}",
        )

        # Case 2 (positive): SIGTERM mid-interval drains and exits promptly.
        drain_health = tmp / "svc2-health.json"
        proc = subprocess.Popen(
            [
                *cli(),
                "monitor",
                "--db",
                str(tmp / "svc2.db"),
                "--config",
                str(cfg),
                "--iterations",
                "0",
                "--interval-seconds",
                "300",
                "--health-file",
                str(drain_health),
                "--collect-only",
            ],
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not drain_health.is_file() and proc.poll() is None:
            time.sleep(0.05)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
            drained = True
        except subprocess.TimeoutExpired:
            proc.kill()
            drained = False
        elapsed = time.monotonic() - started
        failures += not report(
            "SIGTERM drains promptly instead of waiting out the interval",
            drained and proc.returncode == 0 and elapsed < 20,
            f"exit={proc.returncode} in {elapsed:.1f}s",
        )

        # Case 3 (bootstrap negative): zero valid probes fabricate no work.
        # Monitor remains a supervised idle process and exposes the empty task
        # set in health; when probe bindings appear later the same process
        # starts collecting without a manual restart.
        empty_cfg = tmp / "empty.json"
        empty_cfg.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}))
        empty_db = tmp / "svc3.db"
        empty_health = tmp / "empty-health.json"
        bad = subprocess.Popen(
            [
                *cli(),
                "monitor",
                "--db",
                str(empty_db),
                "--config",
                str(empty_cfg),
                "--iterations",
                "0",
                "--interval-seconds",
                "1",
                "--health-file",
                str(empty_health),
                "--collect-only",
            ],
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        def health_after(cycles, configured_tasks=None):
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if empty_health.is_file():
                    try:
                        doc = json.loads(empty_health.read_text())
                    except json.JSONDecodeError:
                        doc = {}
                    if doc.get("cycles", 0) >= cycles and (
                        configured_tasks is None or doc.get("configured_tasks") == configured_tasks
                    ):
                        return doc
                if bad.poll() is not None:
                    return {}
                time.sleep(0.05)
            return {}

        first = health_after(1)
        make_config(empty_cfg, good_probe=True, bad_probe=False)
        second = health_after(2, configured_tasks=1)
        try:
            with sqlite3.connect(empty_db) as connection:
                observations = connection.execute("SELECT count(*) FROM metewright_observations").fetchone()[0]
        except sqlite3.Error:
            observations = 0
        if bad.poll() is None:
            bad.terminate()
        try:
            _stdout, stderr = bad.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            bad.kill()
            _stdout, stderr = bad.communicate(timeout=5)
        failures += not report(
            "zero configured probes idle explicitly, then live config bootstrap collects",
            first.get("configured_tasks") == 0
            and first.get("probes_ok") == 0
            and second.get("configured_tasks") == 1
            and observations >= 1
            and bad.returncode == 0
            and "collector is idle" in stderr,
            f"first={first} second={second} observations={observations} rc={bad.returncode}",
        )

        # Case 4: unit template renders without leftover placeholders.
        render = subprocess.run(
            ["bash", str(ROOT / "scripts" / "install-service.sh"), "--print"],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
            env={**os.environ, "METEWRIGHT": "/usr/bin/metewright"},
        )
        failures += not report(
            "install-service.sh --print renders a complete unit",
            render.returncode == 0 and "@" not in render.stdout and "ExecStart=" in render.stdout,
            f"rc={render.returncode}",
        )

    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
