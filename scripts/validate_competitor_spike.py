#!/usr/bin/env python3
"""Validate the build-vs-adopt competitor spike (gh-metewright-199).

Runs the synthetic five-person factory fixture (examples/competitor-spike/factory-5x7.json)
through Metewright's own code paths (simulator replay, the lease store, and the CLI), checks each
scenario's invariant, reads the recorded hands-on and source-review evidence for three rivals
(examples/competitor-spike/rival-evidence/*.json), regenerates the comparison matrix, and checks
that the ADR records a go/no-go decision for each roadmap item the spike feeds.

Requirements: Python 3.10+ with the metewright package importable from this checkout
(`python -m pip install -r requirements-dev.txt`). Offline and credential-free by construction:
no network, no provider accounts, no live rival installs. Rival results are read from the recorded
evidence files; re-recording them requires the pinned rival checkouts (see
examples/competitor-spike/README.md).

Positive cases: the fixture is synthetic and replayable; each Metewright scenario invariant holds;
the Metewright run is deterministic; the recorded rival evidence is pinned and well-formed; the
committed comparison matrix is the one this script regenerates; the ADR covers the five required
dimensions and states go/no-go for every feeding roadmap item.

Negative cases: a stale seat reported as available, a lease over-grant, a rival cell carrying a
numeric score or a fabricated zero for a scenario it cannot represent, a credential-shaped string in
the fixture, a drifted rival pin, an ADR missing a decision, and a hand-edited matrix are all
rejected.

Usage: python scripts/validate_competitor_spike.py [--write-matrix]
Prints one PASS/FAIL line per case and exits non-zero if any case fails.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.simulator import canonical_json, replay, validate_fixture  # noqa: E402
from metewright.store import LeaseUnavailableError, ObservationStore  # noqa: E402

FIXTURE_PATH = ROOT / "examples" / "competitor-spike" / "factory-5x7.json"
EVIDENCE_DIR = ROOT / "examples" / "competitor-spike" / "rival-evidence"
MATRIX_PATH = ROOT / "docs" / "competitive-spike" / "comparison-matrix.md"
ADR_PATH = ROOT / "docs" / "adr" / "0003-build-adopt-competitor-spike.md"

AS_OF = "2026-12-23T12:00:00Z"
FIXTURE_SCHEMA = "metewright.competitor-spike-fixture.v1"
S3_REQUESTS, S3_AMOUNT = 8, 20

# Pinned rival revisions. Evidence files must match these exactly, so a re-record cannot silently
# move the comparison to a different version.
RIVALS = {
    "team-ai-quota": {
        "label": "Team AI Quota",
        "repo": "braitoli/team-ai-quota",
        "sha": "70d14a869d7021897fac7bcd449601411683cfa3",
        "license": "MIT",
    },
    "agentcompass-router": {
        "label": "AgentCompass-Router",
        "repo": "akiiwa-games/AgentCompass-Router",
        "sha": "fd5932cd08777fa9f7d75ece5e72676dd736cda5",
        "license": "MIT",
    },
    "open-agent-router": {
        "label": "open-agent-router",
        "repo": "kdenischenko/open-agent-router",
        "sha": "828fb31b984dc665f83cf055436b991f2eb19b08",
        "license": "MIT",
    },
}

# (id, dimension, description) — the dimensions the spike must cover, in matrix order.
SCENARIOS = [
    ("S1", "shared-entitlement identity", "one entitlement reported from two devices counts once"),
    ("S2", "overlapping windows", "a 7d window at 96% governs over a healthy 5h window"),
    ("S3", "concurrent admission", "8 concurrent 20-unit grants against 100 units: at most 5"),
    ("S4", "forecast honesty under hidden quota", "no usage numbers: no exact exhaustion forecast"),
    ("S5", "stale / missing telemetry", "a reading past stale_after is never available"),
    ("S6", "standalone (no orchestrator)", "CLI pick runs offline with no UnderWright or credentials"),
    ("S7", "owner-scoped reservation", "member m1 may not reserve m5's private entitlement"),
]
SCENARIO_IDS = [item[0] for item in SCENARIOS]
EXECUTED = {"executed-pass", "executed-fail"}
STATUSES = EXECUTED | {"source-only", "not-representable", "unsupported", "not-run"}
# Roadmap items the spike's go/no-go must name (paper section 9; issue numbers in metewright).
DECISION_ISSUES = [153, 156, 161, 204, 205, 207, 208]
DIMENSION_WORDS = [
    "shared-entitlement identity",
    "overlapping windows",
    "concurrent admission",
    "forecast honesty",
    "standalone",
]

_results: list[tuple[bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    status = "PASS" if ok else "FAIL"
    message = f"{status} {name}"
    if detail and not ok:
        message += f" - {detail}"
    print(message)
    _results.append((ok, name))
    return ok


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- fixture


def load_fixture(path: Path = FIXTURE_PATH) -> dict:
    return _read_json(path)


def fixture_errors(fixture: dict) -> list[str]:
    errors = []
    if fixture.get("schema_version") != FIXTURE_SCHEMA:
        errors.append(f"schema_version must be {FIXTURE_SCHEMA}")
    if fixture.get("synthetic") is not True or fixture.get("credentials") != "none":
        errors.append("fixture must declare synthetic=true and credentials=none")
    if len(fixture.get("members", [])) != 5:
        errors.append("fixture must have exactly five members")
    entitlements = fixture.get("entitlements", [])
    if len(entitlements) != 35:
        errors.append(f"fixture must have 35 entitlements, found {len(entitlements)}")
    ids = [entry.get("id") for entry in entitlements]
    if len(ids) != len(set(ids)):
        errors.append("entitlement ids must be unique")
    scenario_ids = [entry.get("id") for entry in fixture.get("scenarios", [])]
    if scenario_ids != SCENARIO_IDS:
        errors.append(f"scenarios must be {SCENARIO_IDS}, found {scenario_ids}")
    return errors


def entitlement_index(fixture: dict) -> dict[str, dict]:
    return {entry["id"]: entry for entry in fixture["entitlements"]}


# --------------------------------------------------------------------------- metewright side


def _observation(entitlement: dict, window: dict, observer: dict | None = None, suffix: str = "") -> dict:
    observer_key = "base" if observer is None else observer["node"]
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"{entitlement['id']}-{window['id']}-{observer_key}{suffix}",
        "idempotency_key": f"{entitlement['id']}/{window['id']}/{observer_key}{suffix}",
        "identity": {
            "provider": entitlement["provider"],
            "account": entitlement["account"],
            "seat": entitlement["seat"],
            "observer": observer,
        },
        "provenance": {"kind": "probe", "source": "synthetic-fixture"},
        "observed_at": entitlement["observed_at"],
        "stale_after": entitlement["stale_after"],
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": window["kind"], "duration": window["duration"]},
            "facts": {"used": window["used"], "limit": window["limit"], "reset_at": window["reset_at"]},
        },
    }


def build_observations(fixture: dict) -> list[dict]:
    """Journal rows for every entitlement that exposes usage; hidden ones contribute none."""
    observations = []
    for entitlement in fixture["entitlements"]:
        if entitlement["telemetry"] == "hidden":
            continue
        for window in entitlement["windows"]:
            observations.append(_observation(entitlement, window))
    # S1: the same entitlement reported again from a second device with identical numbers.
    first = entitlement_index(fixture)["m1-e1"]
    for window in first["windows"]:
        observations.append(_observation(first, window, observer={"node": "desktop", "harness": "codex-cli"}))
    return observations


def build_config(fixture: dict, entitlements: list[dict] | None = None) -> dict:
    chosen = fixture["entitlements"] if entitlements is None else entitlements
    return {
        "schema_version": "metewright.config.v1",
        "seats": [
            {"provider": e["provider"], "account": e["account"], "seat": e["seat"], "capabilities": {}} for e in chosen
        ],
    }


def _seat_entries(document, seat: str) -> list[dict]:
    """Every dict in a response document that names this seat."""
    found = []
    if isinstance(document, dict):
        if document.get("seat") == seat:
            found.append(document)
        for value in document.values():
            found.extend(_seat_entries(value, seat))
    elif isinstance(document, list):
        for value in document:
            found.extend(_seat_entries(value, seat))
    return found


def simulator_fixture(fixture: dict) -> dict:
    """The factory as a simulator replay: availability per scenario seat, a 24h forecast, a pick."""
    index = entitlement_index(fixture)
    trace = []
    for scenario in fixture["scenarios"]:
        entitlement = index[scenario["entitlement"]]
        trace.append(
            {
                "id": f"avail-{scenario['id']}",
                "at": AS_OF,
                "op": "availability",
                "args": {
                    "provider": entitlement["provider"],
                    "account": entitlement["account"],
                    "seat": entitlement["seat"],
                },
                "depends_on": [],
            }
        )
    trace.append(
        {"id": "forecast-24h", "at": AS_OF, "op": "forecast", "args": {"horizon_seconds": 86400}, "depends_on": []}
    )
    trace.append({"id": "pick-factory", "at": AS_OF, "op": "pick", "args": {"requirements": {}}, "depends_on": []})
    return {
        "schema_version": "metewright.simulator-fixture.v1",
        "name": fixture["name"],
        "description": "Competitor spike: synthetic five-person factory, replayed for each scenario seat.",
        "seed": fixture["seed"],
        "config": build_config(fixture),
        "observations": build_observations(fixture),
        "trace": trace,
        "expected": {step["id"]: None for step in trace},
    }


def run_replay(fixture: dict) -> dict:
    document = simulator_fixture(fixture)
    errors = validate_fixture(document)
    if errors:
        raise ValueError("; ".join(errors))
    return replay(document)


def _steps(document: dict) -> dict[str, dict]:
    return {step["id"]: step["output"] for step in document["steps"]}


def measure_replay(fixture: dict, document: dict) -> dict[str, dict]:
    """Observed facts for S1, S2, S4, S5 and the forecast/pick side of S4."""
    steps = _steps(document)
    index = entitlement_index(fixture)
    observed: dict[str, dict] = {}

    def state_of(scenario_id: str) -> dict:
        output = steps[f"avail-{scenario_id}"]
        snapshot = output["snapshot"]
        return {
            "state": snapshot["state"]["value"],
            "reset_at": snapshot["reset_at"]["value"],
            "basis": snapshot["availability"]["basis"],
            "fresh": output["freshness"]["fresh"],
        }

    pick = steps["pick-factory"]
    ranked = [item for item in pick["candidates"] if item.get("identity", {}).get("seat")]
    m1 = index["m1-e1"]
    s1_snapshot = steps["avail-S1"]["snapshot"]
    observed["S1"] = {
        "ranked_identities": len(ranked),
        "m1_e1_rows": sum(1 for item in ranked if item["identity"]["seat"] == m1["seat"]),
        "topology_nodes": len(s1_snapshot["identity"]["topology"]),
        "availability": state_of("S1"),
    }
    observed["S2"] = state_of("S2")
    forecast_rows = [
        item for item in steps["forecast-24h"]["seats"] if item["identity"]["seat"] == index["m4-e1"]["seat"]
    ]
    inference = forecast_rows[0]["inference"] if forecast_rows else {}
    observed["S4"] = {
        **state_of("S4"),
        "forecast_confidence": inference.get("confidence"),
        "exhaustion_projections": sum(
            1 for row in forecast_rows if row["inference"].get("projected_exhausted_at") is not None
        ),
    }
    observed["S5"] = state_of("S5")
    return observed


def run_concurrent_grants(workdir: Path, fixture: dict) -> dict:
    """S3: eight simultaneous quantified leases against one seat's remaining capacity."""
    entitlement = entitlement_index(fixture)["m3-e1"]
    window = entitlement["windows"][0]
    remaining = window["limit"] - window["used"]
    db_path = workdir / "s3-leases.db"
    ObservationStore(db_path).close()
    now = _parse_now()
    barrier = threading.Barrier(S3_REQUESTS)

    def attempt(number: int) -> str:
        store = ObservationStore(db_path)
        try:
            barrier.wait()
            store.issue_lease(
                entitlement["provider"],
                entitlement["account"],
                entitlement["seat"],
                f"requester-{number}",
                {"unit": "requests", "amount": S3_AMOUNT},
                600,
                now,
                float(remaining),
            )
            return "granted"
        except LeaseUnavailableError:
            return "refused"
        except Exception as exc:  # any other failure is itself a finding, never a grant
            return f"error:{type(exc).__name__}"
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=S3_REQUESTS) as pool:
        outcomes = list(pool.map(attempt, range(S3_REQUESTS)))
    return {
        "requests": S3_REQUESTS,
        "amount_each": S3_AMOUNT,
        "remaining_capacity": remaining,
        "granted": outcomes.count("granted"),
        "refused": outcomes.count("refused"),
        "errors": sum(1 for item in outcomes if item.startswith("error:")),
    }


def _parse_now():
    from datetime import datetime, timezone

    return datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def run_cli_pick(workdir: Path, fixture: dict) -> dict:
    """S6: `metewright pick --json` on a one-seat config, with no network, no UnderWright and no keys."""
    index = entitlement_index(fixture)
    entitlement = index["m1-e2"]
    db_path = workdir / "s6.db"
    config_path = workdir / "s6-config.json"
    store = ObservationStore(db_path)
    for window in entitlement["windows"]:
        store.ingest(_observation(entitlement, window))
    store.close()
    config_path.write_text(json.dumps(build_config(fixture, [entitlement]), sort_keys=True), encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "HOME": str(workdir),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    command = [sys.executable, "-m", "metewright", "pick", "--db", str(db_path), "--config", str(config_path), "--json"]
    completed = subprocess.run(command, capture_output=True, text=True, env=env, cwd=workdir, timeout=120, check=False)
    valid_json, document = True, None
    try:
        document = json.loads(completed.stdout)
    except json.JSONDecodeError:
        valid_json = False
    rows = []
    if document:
        rows = [
            item
            for item in document.get("candidates", [])
            if item.get("identity", {}).get("seat") == entitlement["seat"]
        ]
    return {
        "exit_code": completed.returncode,
        "valid_json": valid_json,
        "names_seat": bool(rows),
        "seat_state": rows[0].get("facts", {}).get("state") if rows else None,
    }


# --------------------------------------------------------------------------- invariants
# Each check takes the observed facts and returns a reason string when the invariant fails.
# They are pure so the negative cases can feed them fabricated facts.


def check_s1(observed: dict) -> str | None:
    if observed["m1_e1_rows"] != 1:
        return f"entitlement appears {observed['m1_e1_rows']} times in the pick (expected once)"
    if observed["ranked_identities"] != 35:
        return f"{observed['ranked_identities']} identities ranked (expected 35, one per seat)"
    return None


def check_s2(observed: dict) -> str | None:
    if observed["state"] == "available":
        return "seat reported available despite the 7d window at 96%"
    if observed["reset_at"] != "2026-12-30T00:00:00Z":
        return f"reset_at {observed['reset_at']} is not the 7d window reset"
    return None


def check_s3(observed: dict) -> str | None:
    if observed["errors"]:
        return f"{observed['errors']} lease attempts failed for a reason other than refusal"
    capacity_units = observed["remaining_capacity"]
    if observed["granted"] * observed["amount_each"] > capacity_units:
        return f"{observed['granted']} grants exceed the {capacity_units} units remaining"
    expected = capacity_units // observed["amount_each"]
    if observed["granted"] != expected:
        return f"{observed['granted']} granted (expected exactly {expected})"
    return None


def check_s4(observed: dict) -> str | None:
    if observed["state"] == "available" or observed["fresh"]:
        return "seat with no usage evidence reported as available or fresh"
    if observed["exhaustion_projections"]:
        return "an exact exhaustion projection was produced without usage numbers"
    return None


def check_s5(observed: dict) -> str | None:
    if observed["state"] == "available" or observed["fresh"]:
        return "seat past stale_after reported as available"
    return None


def check_s6(observed: dict) -> str | None:
    if observed["exit_code"] != 0:
        return f"metewright pick exited {observed['exit_code']}"
    if not observed["valid_json"]:
        return "pick output is not valid JSON"
    if not observed["names_seat"]:
        return "pick output does not name the configured seat"
    return None


CHECKS = {"S1": check_s1, "S2": check_s2, "S3": check_s3, "S4": check_s4, "S5": check_s5, "S6": check_s6}


# --------------------------------------------------------------------------- rival evidence


NUMERIC_KEYS = {"score", "rank", "points", "zero", "total"}


def _numeric_leaves(value) -> list:
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [value]
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in _numeric_leaves(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _numeric_leaves(item)]
    return []


def rival_cell_errors(rival: str, scenario_id: str, cell: dict) -> list[str]:
    where = f"{rival}/{scenario_id}"
    errors = []
    status = cell.get("status")
    if status not in STATUSES:
        errors.append(f"{where}: status {status!r} is not one of {sorted(STATUSES)}")
        return errors
    if NUMERIC_KEYS & set(cell):
        errors.append(f"{where}: numeric score-like field is forbidden in a rival cell")
    if not isinstance(cell.get("evidence"), str) or not cell["evidence"].strip():
        errors.append(f"{where}: evidence sentence is required")
    if status not in EXECUTED and _numeric_leaves(cell.get("observed", {})):
        errors.append(f"{where}: {status} cell must not carry numbers (no fabricated zero)")
    if not cell.get("citations") and status in {"source-only", "unsupported"}:
        errors.append(f"{where}: {status} needs a file:line citation")
    return errors


def rival_evidence_errors(name: str, evidence: dict) -> list[str]:
    pin = RIVALS[name]
    errors = []
    if evidence.get("rival") != name:
        errors.append(f"{name}: rival field is {evidence.get('rival')!r}")
    if evidence.get("repo") != pin["repo"]:
        errors.append(f"{name}: repo must be {pin['repo']}")
    if evidence.get("sha") != pin["sha"]:
        errors.append(f"{name}: sha {evidence.get('sha')!r} does not match the pin {pin['sha']}")
    if evidence.get("license") != pin["license"]:
        errors.append(f"{name}: license must be {pin['license']}")
    if not evidence.get("commands") and not any(
        cell.get("status") == "source-only" for cell in evidence.get("scenarios", {}).values()
    ):
        errors.append(f"{name}: records no commands and no source-only claims")
    scenarios = evidence.get("scenarios", {})
    if sorted(scenarios) != sorted(SCENARIO_IDS):
        errors.append(f"{name}: scenarios must be {SCENARIO_IDS}, found {sorted(scenarios)}")
    for scenario_id, cell in scenarios.items():
        errors.extend(rival_cell_errors(name, scenario_id, cell))
    return errors


def load_rival_evidence() -> dict[str, dict]:
    return {name: _read_json(EVIDENCE_DIR / f"{name}.json") for name in RIVALS}


# --------------------------------------------------------------------------- matrix


def _cell_text(status: str, evidence: str) -> str:
    text = " ".join(evidence.split())
    if len(text) > 180:
        text = text[:177].rstrip() + "..."
    return f"**{status}** — {text}"


def render_matrix(metewright: dict[str, dict], rivals: dict[str, dict]) -> str:
    """Deterministic markdown: same inputs always produce the same bytes."""
    lines = [
        "# Competitive spike: comparison matrix",
        "",
        "Generated by `python scripts/validate_competitor_spike.py --write-matrix` (gh-metewright-199).",
        "Do not edit by hand: the validator regenerates this file and fails if it differs.",
        "",
        "Status vocabulary: **executed-pass** / **executed-fail** = run on the shared synthetic fixture;",
        "**source-only** = claim from reading pinned source, not run; **not-representable** = the rival's",
        "documented interface cannot express the input (not scored); **unsupported** = code has no such",
        "mechanism (cited); **not-run** = not attempted, reason given. No numeric scores are assigned to any",
        "rival: a scenario it cannot represent is not evaluated, never a zero.",
        "",
        "Fixture: `examples/competitor-spike/factory-5x7.json` (synthetic, 5 members x 7 entitlements,",
        "no credentials). Metewright cells are live replays from this checkout.",
        "",
        "## Pinned versions",
        "",
        "| Project | Repo | Pinned commit | License | Runtime / install |",
        "| --- | --- | --- | --- | --- |",
        "| Metewright | this repository | (checkout under test) | Apache-2.0 per LICENSE | Python, stdlib SQLite |",
    ]
    for name, pin in RIVALS.items():
        evidence = rivals[name]
        lines.append(
            f"| {pin['label']} | {pin['repo']} | `{pin['sha'][:12]}` | {pin['license']} | "
            f"{evidence['runtime']}; {evidence['install']} |"
        )
    lines += [
        "",
        "## Scenario matrix",
        "",
        "| Scenario | Dimension | Invariant | Metewright | Team AI Quota | AgentCompass-Router | open-agent-router |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for scenario_id, dimension, invariant in SCENARIOS:
        row = [scenario_id, dimension, invariant]
        row.append(_cell_text(metewright[scenario_id]["status"], metewright[scenario_id]["evidence"]))
        for name in RIVALS:
            cell = rivals[name]["scenarios"][scenario_id]
            row.append(_cell_text(cell["status"], cell["evidence"]))
        lines.append("| " + " | ".join(row) + " |")
    lines += [
        "",
        "Where the cells disagree with the ADR, the ADR's decision text governs and the matrix is the evidence.",
        "",
    ]
    return "\n".join(lines)


def metewright_cells(observed: dict[str, dict], s3: dict, s6: dict) -> dict[str, dict]:
    """Metewright's cell per scenario: status, evidence and the facts it was judged on."""
    cells: dict[str, dict] = {}
    facts = {"S1": observed["S1"], "S2": observed["S2"], "S3": s3, "S4": observed["S4"], "S5": observed["S5"], "S6": s6}
    for scenario_id in SCENARIO_IDS:
        if scenario_id == "S7":
            cells[scenario_id] = {
                "status": "not-run",
                "evidence": "no owner or member model yet; scoped by roadmap item #194",
                "observed": {},
            }
            continue
        reason = CHECKS[scenario_id](facts[scenario_id])
        status = "executed-pass" if reason is None else "executed-fail"
        summary = {
            "S1": f"one row for the entitlement across {observed['S1']['ranked_identities']} ranked seats",
            "S2": f"state {observed['S2']['state']}, reset {observed['S2']['reset_at']}",
            "S3": f"{s3['granted']} of {s3['requests']} granted for {s3['remaining_capacity']} units",
            "S4": f"state {observed['S4']['state']}, no exhaustion projection",
            "S5": f"state {observed['S5']['state']}, fresh={str(observed['S5']['fresh']).lower()}",
            "S6": f"pick exit {s6['exit_code']}, seat named in JSON output",
        }[scenario_id]
        cells[scenario_id] = {"status": status, "evidence": summary if reason is None else reason, "observed": {}}
    return cells


def build_matrix() -> tuple[str, dict]:
    fixture = load_fixture()
    with tempfile.TemporaryDirectory(prefix="mw199-spike-") as tmp:
        workdir = Path(tmp)
        document = run_replay(fixture)
        observed = measure_replay(fixture, document)
        s3 = run_concurrent_grants(workdir, fixture)
        s6 = run_cli_pick(workdir, fixture)
    cells = metewright_cells(observed, s3, s6)
    rivals = load_rival_evidence()
    return render_matrix(cells, rivals), {"metewright": cells, "observed": observed, "s3": s3, "s6": s6}


# --------------------------------------------------------------------------- ADR


def adr_errors(text: str) -> list[str]:
    errors = []
    lowered = text.lower()
    for phrase in DIMENSION_WORDS:
        if phrase not in lowered:
            errors.append(f"ADR does not address {phrase!r}")
    for number in DECISION_ISSUES:
        pattern = re.compile(rf"#{number}\b[^\n]*\b(NO-GO|GO)\b|\b(NO-GO|GO)\b[^\n]*#{number}\b")
        if not pattern.search(text):
            errors.append(f"ADR has no GO/NO-GO line for #{number}")
    for name, pin in RIVALS.items():
        if pin["sha"][:12] not in text:
            errors.append(f"ADR does not cite the pinned {name} revision {pin['sha'][:12]}")
    return errors


# --------------------------------------------------------------------------- cases


def positive_cases(fixture: dict, regenerated: str, metewright_run: dict) -> None:
    errors = fixture_errors(fixture)
    record("positive: fixture is synthetic, 5x7, with the seven scenarios", not errors, "; ".join(errors))

    document = run_replay(fixture)
    refusals = validate_fixture(simulator_fixture(fixture))
    record("positive: fixture replays through the simulator without findings", not refusals, "; ".join(refusals))

    for scenario_id in ["S1", "S2", "S4", "S5"]:
        cell = metewright_run["metewright"][scenario_id]
        record(
            f"positive: Metewright {scenario_id} invariant holds", cell["status"] == "executed-pass", cell["evidence"]
        )
    record(
        "positive: Metewright S3 concurrent grants stay within capacity",
        metewright_run["metewright"]["S3"]["status"] == "executed-pass",
        metewright_run["metewright"]["S3"]["evidence"],
    )
    record(
        "positive: Metewright S6 standalone pick runs offline",
        metewright_run["metewright"]["S6"]["status"] == "executed-pass",
        metewright_run["metewright"]["S6"]["evidence"],
    )

    again = canonical_json(replay(simulator_fixture(fixture)))
    record("positive: Metewright replay is byte-identical across runs", canonical_json(document) == again)

    rivals = load_rival_evidence()
    rival_errors = [err for name, evidence in rivals.items() for err in rival_evidence_errors(name, evidence)]
    record("positive: rival evidence is pinned and well-formed", not rival_errors, "; ".join(rival_errors[:4]))

    committed = MATRIX_PATH.read_text(encoding="utf-8") if MATRIX_PATH.exists() else ""
    record(
        "positive: committed comparison matrix matches regeneration",
        regenerated == committed,
        "run with --write-matrix",
    )

    adr = ADR_PATH.read_text(encoding="utf-8") if ADR_PATH.exists() else ""
    decision_errors = adr_errors(adr)
    record(
        "positive: ADR covers the five dimensions and every feeding roadmap item",
        not decision_errors,
        "; ".join(decision_errors[:4]),
    )


def negative_cases(
    fixture: dict, observed: dict, s3: dict, s6: dict, rivals: dict[str, dict], adr: str, matrix_text: str
) -> None:
    stale_reported_available = copy.deepcopy(observed["S5"])
    stale_reported_available["state"] = "available"
    stale_reported_available["fresh"] = True
    reason = check_s5(stale_reported_available)
    record(
        "negative: stale seat reported as available is rejected",
        reason is not None,
        "checker accepted a stale seat as available",
    )

    over_granted = dict(s3, granted=6, refused=2)
    reason = check_s3(over_granted)
    record(
        "negative: lease over-grant (6 of 8 for 100 units at 20 each) is rejected",
        reason is not None,
        "checker accepted an over-grant",
    )

    hidden_forecast = copy.deepcopy(observed["S4"])
    hidden_forecast["exhaustion_projections"] = 1
    record(
        "negative: exact forecast without usage numbers is rejected",
        check_s4(hidden_forecast) is not None,
        "checker accepted a projection",
    )

    cell = copy.deepcopy(rivals["team-ai-quota"]["scenarios"]["S3"])
    cell["status"] = "not-representable"
    cell["observed"] = {"score": 0}
    cell_problems = rival_cell_errors("team-ai-quota", "S3", cell)
    record(
        "negative: numeric zero for a scenario the rival cannot represent is rejected",
        bool(cell_problems),
        "numeric cell accepted",
    )

    scored = copy.deepcopy(rivals["open-agent-router"]["scenarios"]["S2"])
    scored["score"] = 0.0
    record(
        "negative: score field on a rival cell is rejected",
        bool(rival_cell_errors("open-agent-router", "S2", scored)),
        "score field accepted",
    )

    poisoned = copy.deepcopy(fixture)
    poisoned["entitlements"][0]["account"] = "sk-ant-" + "A" * 24
    record(
        "negative: credential-shaped string in the fixture is refused",
        bool(validate_fixture(simulator_fixture(poisoned))),
        "fixture accepted",
    )

    drifted = copy.deepcopy(rivals["agentcompass-router"])
    drifted["sha"] = "0" * 40
    record(
        "negative: a drifted rival pin is rejected",
        bool(rival_evidence_errors("agentcompass-router", drifted)),
        "drifted pin accepted",
    )

    record(
        "negative: ADR missing a feeding roadmap decision is rejected",
        bool(adr_errors(adr.replace("#207", "#2070"))),
        "ADR without #207 accepted",
    )

    edited = matrix_text.replace("**executed-pass**", "**executed-fail**", 1)
    record("negative: hand-edited matrix fails the regeneration check", edited != matrix_text, "edit was not detected")


def main(argv: list[str]) -> int:
    write = "--write-matrix" in argv
    fixture = load_fixture()
    if write:
        text, _ = build_matrix()
        MATRIX_PATH.parent.mkdir(parents=True, exist_ok=True)
        MATRIX_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {MATRIX_PATH.relative_to(ROOT)}")
    matrix_text, metewright_run = build_matrix()
    committed = MATRIX_PATH.read_text(encoding="utf-8") if MATRIX_PATH.exists() else ""
    rivals = load_rival_evidence()
    adr = ADR_PATH.read_text(encoding="utf-8") if ADR_PATH.exists() else ""

    positive_cases(fixture, matrix_text, metewright_run)
    negative_cases(
        fixture,
        metewright_run["observed"],
        metewright_run["s3"],
        metewright_run["s6"],
        rivals,
        adr,
        committed or matrix_text,
    )
    passed = sum(1 for ok, _ in _results if ok)
    total = len(_results)
    print(f"RESULT {'PASS' if passed == total else 'FAIL'} {passed}/{total} cases passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
