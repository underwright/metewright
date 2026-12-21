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

Negative:
  - a registered seat WITHOUT probe bindings reports collecting=false with a
    note (the write does not silently do nothing)
  - malformed seat PUT (missing seat) is rejected with 400
  - a disabled seat is not reported as an active seat in status

Usage:
  python scripts/validate_seat_editing.py

Requirements: the repo's Python package importable (dev venv or `pip install -e .`).
Fixtures: a temp directory holding an empty-replay fixture file and a throwaway
SQLite journal; nothing is written outside it. Teardown removes the directory.
Positive "UI" registration is exercised through the same `register_seat` entry
point the HTTP PUT handler calls. Probe bindings are added to the in-memory
config the way PUT /v1/config persists them. Exits non-zero on any FAIL.
"""

import json
import shutil
import sys
import tempfile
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


def journal_count(store, provider, seat):
    return len(store.observations_for_identity(provider, "default", seat))


def run_cycle(store, config):
    return collect_now(store, config)


def probe_binding(fixture_file):
    return [{"name": "fixture", "options": {"fixture_file": str(fixture_file)}}]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="validate-seat-editing-"))
    try:
        fixture = tmp / "empty.json"
        fixture.write_text("[]", encoding="utf-8")
        store = ObservationStore(tmp / "mw.db")

        # Config already binds probes to 'alpha' and 'beta'. 'ui-new' is registered
        # via the dashboard with no config entry yet. Accounts are explicit: an
        # account-less seat journals under "unknown" (separate identity bug).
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

        # Disabled seat must not be reported as an active/healthy seat in status
        # (gh-111 contract: soft-disabled seats leave /v1/status).
        status = status_document(store, config)
        alpha_rows = [
            s for s in status.get("seats", []) if s.get("identity", {}).get("seat") == "alpha"
        ]
        report(
            "negative: disabled seat is not reported as an active seat in status",
            not alpha_rows,
            json.dumps([s.get("state") for s in alpha_rows]),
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
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"RESULT {'FAIL' if failures else 'PASS'} ({failures} failing)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
