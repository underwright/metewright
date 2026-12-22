#!/usr/bin/env python3
"""Validate that dashboard/API seat editing is operationally real (gh-182).

Before the fix, PUT /v1/seats only wrote a registry row that collection never
read, so a UI-disabled seat kept journaling and a registration without probe
bindings silently never collected. Cases:

Positive:
  - a seat with probe bindings collects on a cycle (journal grows) [baseline]
  - PUT /v1/seats disabled=true stops collection for that seat (journal delta 0)
    while other seats keep collecting
  - PUT /v1/seats disabled=false re-enables collection on the next cycle
  - a registered seat WITH probe bindings reports collecting=true in the response
  - a disabled seat remains visible in status as disabled rather than
    disappearing or looking active
  - an already-running monitor observes disable/re-enable registry writes and
    new config probe bindings on later cycles without a restart
  - an account-less UI-registered seat keeps one null-account identity from
    registry/config through collected observations and status

Negative:
  - a registered seat WITHOUT probe bindings reports collecting=false with a
    note (the write does not silently do nothing)
  - malformed seat PUT (missing seat) is rejected with 400

Usage:
  python scripts/validate_seat_editing.py

Requirements: the repo's Python package importable (dev venv or `pip install -e .`).
Fixtures: a temp directory holding an empty-replay fixture file and a throwaway
SQLite journal; nothing is written outside it. Teardown removes the directory.
Positive "UI" registration is exercised through the same `register_seat` entry
point the HTTP PUT handler calls for the direct cases; the running-monitor
cases use real HTTP `PUT /v1/seats` and `PUT /v1/config` requests against a
live service sharing the monitor's store/config. Exits non-zero on any FAIL.
"""

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.api import register_seat  # noqa: E402
from metewright.collection import collect_now  # noqa: E402
from metewright.service import status_document  # noqa: E402
from metewright.store import ObservationStore  # noqa: E402

failures = 0


def report(name, ok, detail=""):
    global failures
    if not ok:
        failures += 1
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def journal_count(store, provider, seat, account="default"):
    return len(store.observations_for_identity(provider, account, seat))


def run_cycle(store, config):
    return collect_now(store, config)


def probe_binding(fixture_file):
    return [{"name": "fixture", "options": {"fixture_file": str(fixture_file)}}]


def cli_command():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def api_request(url, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {}
    except OSError:
        return 0, {}


def start_api_server(config_path, db_path):
    port = free_port()
    proc = subprocess.Popen(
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
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return proc, base, False
        status, _ = api_request(base + "/v1/status")
        if status == 200:
            return proc, base, True
        time.sleep(0.05)
    return proc, base, False


def write_monitor_config(path, seats):
    path.write_text(
        json.dumps({"schema_version": "metewright.config.v1", "seats": seats}, indent=2) + "\n",
        encoding="utf-8",
    )


def health_cycles(path):
    try:
        return int(json.loads(path.read_text(encoding="utf-8")).get("cycles") or 0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0


def wait_for_cycle(path, minimum, timeout=8):
    deadline = time.monotonic() + timeout
    cycles = health_cycles(path)
    while time.monotonic() < deadline and cycles < minimum:
        time.sleep(0.05)
        cycles = health_cycles(path)
    return cycles


def validate_running_monitor(tmp, fixture):
    """A long-running collector observes registry/config writes without a restart."""
    monitor_db = tmp / "monitor.db"
    monitor_config = tmp / "monitor-config.json"
    health = tmp / "monitor-health.json"
    alpha = {"provider": "fixture-a", "account": "default", "seat": "alpha", "probes": probe_binding(fixture)}
    write_monitor_config(monitor_config, [alpha])
    control = ObservationStore(monitor_db)
    proc = subprocess.Popen(
        [
            *cli_command(),
            "monitor",
            "--db",
            str(monitor_db),
            "--config",
            str(monitor_config),
            "--iterations",
            "0",
            "--interval-seconds",
            "1",
            "--health-file",
            str(health),
            "--collect-only",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    api_proc, base, api_ready = start_api_server(monitor_config, monitor_db)
    stdout = stderr = ""
    try:
        report(
            "positive: API server starts for dashboard write path",
            api_ready,
            f"base={base} rc={api_proc.poll()}",
        )
        first_cycles = wait_for_cycle(health, 1)
        first_alpha = journal_count(control, "fixture-a", "alpha")
        report(
            "positive: long-running monitor completes its first fixture cycle",
            first_cycles >= 1 and first_alpha >= 1,
            f"cycles={first_cycles} alpha observations={first_alpha}",
        )

        # The dashboard disable write lands in the shared registry while the monitor is asleep.
        put_status, _put_body = api_request(
            base + "/v1/seats",
            "PUT",
            {"provider": "fixture-a", "seat": "alpha", "account": "default", "disabled": True},
        )
        disabled_before = journal_count(control, "fixture-a", "alpha")
        disabled_cycles = wait_for_cycle(health, first_cycles + 1)
        disabled_after = journal_count(control, "fixture-a", "alpha")
        report(
            "positive: running monitor observes a dashboard disable without restart",
            put_status == 200 and disabled_cycles >= first_cycles + 1 and disabled_after == disabled_before,
            f"put={put_status} cycles={first_cycles}->{disabled_cycles} alpha delta={disabled_after - disabled_before}",
        )

        # The probe editor writes config.json through PUT /v1/config while the same monitor keeps running.
        next_config = json.loads(monitor_config.read_text(encoding="utf-8"))
        next_config["seats"].append(
            {"provider": "fixture-a", "account": "default", "seat": "ui-new", "probes": probe_binding(fixture)}
        )
        config_status, _config_body = api_request(base + "/v1/config", "PUT", next_config)
        bound_before = journal_count(control, "fixture-a", "ui-new")
        bound_cycles = wait_for_cycle(health, disabled_cycles + 1)
        bound_after = journal_count(control, "fixture-a", "ui-new")
        report(
            "positive: running monitor picks up new probe bindings from config without restart",
            config_status == 200 and bound_cycles >= disabled_cycles + 1 and bound_after > bound_before,
            f"config_put={config_status} cycles={disabled_cycles}->{bound_cycles} "
            f"ui-new delta={bound_after - bound_before}",
        )

        # Account-less dashboard registration must keep one null-account identity
        # end to end rather than splitting registry/config null from probe "unknown".
        null_seat_status, _null_seat_body = api_request(
            base + "/v1/seats", "PUT", {"provider": "fixture-a", "seat": "ui-null"}
        )
        null_config = json.loads(monitor_config.read_text(encoding="utf-8"))
        null_config["seats"].append({"provider": "fixture-a", "seat": "ui-null", "probes": probe_binding(fixture)})
        null_config_status, _null_config_body = api_request(base + "/v1/config", "PUT", null_config)
        null_before = journal_count(control, "fixture-a", "ui-null", account=None)
        null_cycles = wait_for_cycle(health, bound_cycles + 1)
        null_after = journal_count(control, "fixture-a", "ui-null", account=None)
        unknown_after = journal_count(control, "fixture-a", "ui-null", account="unknown")
        status_code, status_body = api_request(base + "/v1/status")
        null_rows = [row for row in status_body.get("seats", []) if row.get("identity", {}).get("seat") == "ui-null"]
        report(
            "positive: account-less UI seat collects under one null-account identity",
            null_seat_status in (200, 201)
            and null_config_status == 200
            and null_cycles >= bound_cycles + 1
            and null_after > null_before
            and unknown_after == 0
            and status_code == 200
            and len(null_rows) == 1
            and null_rows[0].get("identity", {}).get("account") is None,
            f"seat_put={null_seat_status} config_put={null_config_status} cycles={bound_cycles}->{null_cycles} "
            f"null delta={null_after - null_before} unknown={unknown_after} rows={null_rows}",
        )

        # Re-enabling is likewise observed by the already-running collector.
        reenable_status, _reenable_body = api_request(
            base + "/v1/seats",
            "PUT",
            {"provider": "fixture-a", "seat": "alpha", "account": "default", "disabled": False},
        )
        resumed_before = journal_count(control, "fixture-a", "alpha")
        resumed_cycles = wait_for_cycle(health, null_cycles + 1)
        resumed_after = journal_count(control, "fixture-a", "alpha")
        report(
            "positive: running monitor observes a dashboard re-enable without restart",
            reenable_status == 200 and resumed_cycles >= null_cycles + 1 and resumed_after > resumed_before,
            f"put={reenable_status} cycles={null_cycles}->{resumed_cycles} "
            f"alpha delta={resumed_after - resumed_before}",
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate(timeout=5)
            report("negative: running monitor terminates cleanly after validation", False, "SIGTERM did not drain")
        if api_proc.poll() is None:
            api_proc.terminate()
        try:
            _api_stdout, _api_stderr = api_proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            api_proc.kill()
            _api_stdout, _api_stderr = api_proc.communicate(timeout=5)
        control.close()
    report(
        "positive: running monitor drains cleanly after registry/config mutations",
        proc.returncode == 0,
        f"rc={proc.returncode} stderr={stderr[-300:]} stdout={stdout[-160:]}",
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="validate-seat-editing-"))
    try:
        fixture = tmp / "empty.json"
        fixture.write_text("[]", encoding="utf-8")
        store = ObservationStore(tmp / "mw.db")

        # Config already binds probes to 'alpha' and 'beta'. 'ui-new' is registered
        # via the dashboard with no config entry yet. Account-less identity is
        # covered end to end in the running-monitor cases below.
        config = {
            "seats": [
                {"provider": "fixture-a", "account": "default", "seat": "alpha", "probes": probe_binding(fixture)},
                {"provider": "fixture-a", "account": "default", "seat": "beta", "probes": probe_binding(fixture)},
            ]
        }

        # Baseline: a bound seat collects on a cycle.
        before = journal_count(store, "fixture-a", "alpha")
        run_cycle(store, config)
        baseline_delta = journal_count(store, "fixture-a", "alpha") - before
        report(
            "positive: bound seat collects on a cycle (baseline)",
            baseline_delta >= 1,
            f"journal delta={baseline_delta}",
        )

        # Registration WITHOUT probe bindings must not claim it is collecting.
        response, code, error = register_seat(
            store, config, {"provider": "fixture-a", "seat": "ui-new", "account": "default"}
        )
        report(
            "negative: unbound registration reports collecting=false with a note",
            code in (200, 201)
            and response is not None
            and response.get("collecting") is False
            and bool(response.get("collection_note")),
            json.dumps({"code": code, "response": response, "error": error}, default=str)[:300],
        )

        # Bind probes to the UI-registered seat (what the probe editor does via PUT /v1/config).
        config["seats"].append(
            {"provider": "fixture-a", "account": "default", "seat": "ui-new", "probes": probe_binding(fixture)}
        )
        response, code, error = register_seat(
            store, config, {"provider": "fixture-a", "seat": "ui-new", "account": "default"}
        )
        report(
            "positive: registered seat with probe bindings reports collecting=true",
            code in (200, 201) and response is not None and response.get("collecting") is True,
            json.dumps({"code": code, "response": response, "error": error}, default=str)[:300],
        )

        # Disable via the dashboard path: collection must stop for that seat only.
        response, code, error = register_seat(
            store, config, {"provider": "fixture-a", "seat": "alpha", "account": "default", "disabled": True}
        )
        before_alpha = journal_count(store, "fixture-a", "alpha")
        before_beta = journal_count(store, "fixture-a", "beta")
        run_cycle(store, config)
        alpha_delta = journal_count(store, "fixture-a", "alpha") - before_alpha
        beta_delta = journal_count(store, "fixture-a", "beta") - before_beta
        report(
            "positive: UI-disabled seat stops collecting (journal delta 0) while others continue",
            code == 200 and alpha_delta == 0 and beta_delta >= 1,
            f"alpha delta={alpha_delta} beta delta={beta_delta}",
        )

        # A disabled seat remains visible in inventory, explicitly marked disabled
        # rather than silently disappearing or looking healthy.
        status = status_document(store, config)
        alpha_rows = [s for s in status.get("seats", []) if s.get("identity", {}).get("seat") == "alpha"]
        report(
            "positive: disabled seat stays visible as disabled in status",
            len(alpha_rows) == 1
            and alpha_rows[0].get("state") == "disabled"
            and alpha_rows[0].get("disabled") is True
            and alpha_rows[0].get("availability", {}).get("basis") == "operator_disabled",
            json.dumps(alpha_rows, default=str)[:300],
        )

        # Re-enable via the dashboard path: collection resumes on the next cycle.
        response, code, error = register_seat(
            store, config, {"provider": "fixture-a", "seat": "alpha", "account": "default", "disabled": False}
        )
        before_alpha = journal_count(store, "fixture-a", "alpha")
        run_cycle(store, config)
        resumed_delta = journal_count(store, "fixture-a", "alpha") - before_alpha
        report(
            "positive: re-enabled seat resumes collection on the next cycle",
            code == 200 and resumed_delta >= 1 and response.get("disabled") is False,
            f"code={code} journal delta={resumed_delta} disabled={response and response.get('disabled')}",
        )

        # Malformed registration is rejected.
        _, code, _ = register_seat(store, config, {"provider": "fixture-a"})
        report("negative: malformed seat PUT (no seat) is rejected with 400", code == 400, f"code={code}")

        validate_running_monitor(tmp, fixture)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"RESULT {'FAIL' if failures else 'PASS'} ({failures} failing)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
