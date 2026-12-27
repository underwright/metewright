#!/usr/bin/env python3
"""Post-deploy validator for source-trust conformance (gh-206).

Synthetic-only cases:
  1. positive: every registered probe has a complete matrix entry, fixture refs
     exist, and CLI/API probe surfaces expose class + verification date.
  2. positive: fresher same-scope evidence wins reconciliation, while equal-time
     disagreement is conflict/unknown rather than availability.
  3. positive: an adapter provider_error invalidates older same-source affirmative
     evidence immediately and labels the operational collector-health event.
  4. negative: advisory-only, unregistered, stale, or conflicting evidence is
     not strict-eligible.
  5. negative: removing a matrix entry or the Copilot authorization note fails
     manifest validation.

Requirements: run from the repository root with metewright importable
(`pip install -e .` or the dev venv). No live provider credentials are used.
Exits non-zero on any failure.
"""

import copy
import json
import logging
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026, 1, 1, tzinfo=UTC)
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


def iso(moment):
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def observation(minute, used, *, source="muse-usage-probe", stale_minutes=15):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-{minute}-{used}",
        "idempotency_key": f"validate-source-trust/{minute}/{used}/{source}",
        "identity": {"provider": "p", "account": "a", "seat": "s", "observer": {}},
        "provenance": {"kind": "probe", "source": source},
        "observed_at": iso(BASE + timedelta(minutes=minute)),
        "stale_after": iso(BASE + timedelta(minutes=minute + stale_minutes)),
        "signal": {
            "type": "quota_usage",
            "unit": "percent",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": 100, "reset_at": None},
        },
    }


def health(minute, *, status="error", error_class="provider_error", source="muse-usage-probe"):
    row = observation(minute, 0, source=source)
    row["signal"] = {
        "type": "collector_health",
        "unit": None,
        "window": None,
        "facts": {
            "probe": source,
            "probe_version": "0.1.0",
            "status": status,
            "error_class": error_class,
            "cost_class": "non-generative",
            "duration_ms": 1,
            "detail": "synthetic adapter failure",
        },
    }
    return row


def main() -> int:
    try:
        from metewright.api import probes_document
        from metewright.derive import derive_state
        from metewright.probes import PROBES, ProbeResult, health_observation
        from metewright.registry import AGENTS, validate_manifest
        from metewright.source_trust import strict_evidence_assessment
    except ImportError as exc:
        print(f"FAIL metewright package not importable: {exc}")
        return 1

    matrix_agents = [agent for agent in AGENTS if isinstance(agent.get("source_trust"), dict)]
    classes = {agent["probe"]: agent["source_trust"].get("decision_class") for agent in matrix_agents}
    missing_refs = [
        f"{agent['probe']}:{ref}"
        for agent in matrix_agents
        for ref in agent["source_trust"]["fixture_refs"]
        if not (ROOT / ref).is_file()
    ]
    check(
        "positive: matrix covers every registered probe with a decision class and existing fixture refs",
        len(matrix_agents) == len(AGENTS) == len(PROBES)
        and set(classes) == set(PROBES)
        and all(value in {"strict-capable", "advisory-only", "display-only"} for value in classes.values())
        and not missing_refs,
        f"missing_refs={missing_refs}",
    )

    api_probes = probes_document()["probes"]
    api_exposed = all(
        item.get("support_class") == classes[item["name"]]
        and item.get("verified_at")
        and item.get("support", {}).get("strict_eligible") is not None
        for item in api_probes
    )
    check("positive: /v1/probes exposes support class and verification date", api_exposed)

    with tempfile.TemporaryDirectory() as empty_home:
        proc = subprocess.run(
            [sys.executable, "-m", "metewright.cli", "probes"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            env={"PATH": "", "HOME": empty_home},
        )
    cli_exposed = False
    if proc.returncode == 0:
        try:
            cli_rows = json.loads(proc.stdout)
            cli_exposed = all(
                row.get("support", {}).get("decision_class") == classes[row["name"]]
                and row.get("support_class") == classes[row["name"]]
                and row["support"].get("verified_at")
                and row.get("verified_at")
                for row in cli_rows
            )
        except (json.JSONDecodeError, KeyError):
            cli_exposed = False
    check("positive: metewright probes exposes support class and verification date", cli_exposed, proc.stderr[-200:])

    now = BASE + timedelta(minutes=5)
    fresher_worse = derive_state([observation(0, 10), observation(1, 100)], now)
    fresher_better = derive_state([observation(0, 100), observation(1, 10)], now)
    check(
        "positive: conflicting same-scope fixtures reconcile fresher-authoritative-first",
        fresher_worse["state"] == "exhausted"
        and fresher_worse["selected"]["signal"]["facts"]["used"] == 100
        and fresher_better["state"] == "available"
        and fresher_better["selected"]["signal"]["facts"]["used"] == 10,
        f"worse={fresher_worse['state']} better={fresher_better['state']}",
    )
    equal = derive_state([observation(1, 10), observation(1, 100)], now)
    check(
        "positive: unresolved same-time same-scope conflict is unknown/conflict, never green",
        equal["state"] == "unknown" and equal["conflict"] is True,
    )

    degraded = derive_state([observation(0, 10), health(1)], now)
    check(
        "positive: simulated adapter failure degrades prior green evidence immediately",
        degraded["state"] == "unknown" and degraded["degraded_sources"] == ["muse-usage-probe"],
        f"state={degraded['state']} degraded={degraded['degraded_sources']}",
    )
    health_only = derive_state([observation(0, 10), health(1), health(2, status="ok", error_class=None)], now)
    refreshed = derive_state(
        [observation(0, 10), health(1), health(2, status="ok", error_class=None), observation(2, 10)], now
    )
    negative_evidence = derive_state([observation(0, 100), health(1)], now)
    check(
        "positive: health success alone cannot resurrect pre-failure green evidence",
        health_only["state"] == "unknown"
        and health_only["degraded_sources"] == ["muse-usage-probe"]
        and refreshed["state"] == "available"
        and refreshed["degraded_sources"] == []
        and negative_evidence["state"] == "exhausted"
        and negative_evidence["degraded_sources"] == [],
        f"health_only={health_only['state']} refreshed={refreshed['state']} negative={negative_evidence['state']}",
    )

    from metewright.collection import run_collection_task
    from metewright.derive import utc_now
    from metewright.ingest import ingest_validated
    from metewright.store import ObservationStore

    integration_ok = False
    integration_detail = ""
    with tempfile.TemporaryDirectory(prefix="metewright-source-trust-") as tmp:
        store = ObservationStore(str(Path(tmp) / "mw.db"))
        live_now = utc_now()
        green = {
            "schema_version": "metewright.observation.v1",
            "observation_id": "obs-source-trust-green",
            "idempotency_key": "validate-source-trust/end-to-end-green",
            "identity": {
                "provider": "muse",
                "account": "a",
                "seat": "s",
                "observer": {"node": "n", "harness": "muse"},
            },
            "provenance": {"kind": "probe", "source": "muse-usage-probe"},
            "observed_at": iso(live_now - timedelta(minutes=1)),
            "stale_after": iso(live_now + timedelta(minutes=14)),
            "signal": {
                "type": "quota_usage",
                "unit": "percent",
                "window": {"kind": "rolling", "duration": "PT5H"},
                "facts": {"used": 10, "limit": 100, "reset_at": None},
            },
        }
        seeded = ingest_validated(store, green)["accepted"]
        logging.disable(logging.CRITICAL)
        try:
            outcome = run_collection_task(
                store,
                "muse-usage-probe",
                {
                    "provider": "muse",
                    "account": "a",
                    "seat": "s",
                    "node": "n",
                    "harness": "muse",
                    "muse_bin": str(Path(tmp) / "missing-muse"),
                    "timeout": 1,
                },
            )
        finally:
            logging.disable(logging.NOTSET)
        rows = [entry["observation"] for entry in store.journal()]
        integrated = derive_state(rows, utc_now())
        health_rows = [row for row in rows if row["signal"]["type"] == "collector_health"]
        integration_ok = (
            seeded
            and outcome["status"] == "error"
            and outcome["error_class"] == "misconfigured"
            and health_rows
            and health_rows[-1]["signal"]["facts"]["support_class"] == "strict-capable"
            and integrated["state"] == "unknown"
            and integrated["degraded_sources"] == ["muse-usage-probe"]
        )
        integration_detail = f"outcome={outcome['status']}/{outcome['error_class']} state={integrated['state']}"
    check(
        "positive: end-to-end missing-adapter collection degrades journaled green evidence",
        integration_ok,
        integration_detail,
    )

    probe = PROBES["muse-usage-probe"]()
    event = health_observation(
        {"provider": "p", "seat": "s", "observed_at": iso(BASE), "capture_nonce": "fixed"},
        probe,
        ProbeResult([], "error", "provider_error", "synthetic adapter failure", 1),
    )
    check(
        "positive: adapter failure operational event carries health and support labels",
        event["signal"]["type"] == "collector_health"
        and event["signal"]["facts"]["status"] == "error"
        and event["signal"]["facts"]["support_class"] == classes["muse-usage-probe"],
    )

    strict_fresh = derive_state([observation(0, 10)], now)
    strict_assessment = strict_evidence_assessment(strict_fresh["selected"])
    advisory = derive_state([observation(0, 10, source="copilot-internal-user-probe")], now)
    advisory_assessment = strict_evidence_assessment(advisory["selected"])
    unregistered = derive_state([observation(0, 10, source="matrix-less-probe")], now)
    unregistered_assessment = strict_evidence_assessment(unregistered["selected"])
    stale_row = observation(0, 10, stale_minutes=1)
    stale = derive_state([stale_row], now)
    check(
        "negative: stale/advisory/unregistered evidence cannot produce strict AVAILABLE",
        strict_assessment["strict_eligible"] is True
        and advisory["state"] == "available"
        and advisory_assessment["strict_eligible"] is False
        and unregistered_assessment["decision_class"] == "unregistered"
        and unregistered_assessment["strict_eligible"] is False
        and stale["state"] == "unknown"
        and strict_evidence_assessment(stale["selected"])["strict_eligible"] is False,
        f"advisory={advisory_assessment} stale_state={stale['state']}",
    )
    check(
        "negative: same-time conflicting strict evidence is refused for strict use",
        strict_evidence_assessment(equal["selected"])["strict_eligible"] is False,
    )

    missing_matrix = copy.deepcopy(AGENTS)
    missing_matrix[0].pop("source_trust", None)
    missing_errors = validate_manifest(missing_matrix)
    copilot_broken = copy.deepcopy(AGENTS)
    copilot = next(agent for agent in copilot_broken if agent["probe"] == "copilot-internal-user-probe")
    copilot["source_trust"]["authorization"]["note"] = "endpoint note without the required review word"
    copilot_errors = validate_manifest(copilot_broken)
    check(
        "negative: matrix-less probe fails manifest validation",
        any("missing source_trust" in error for error in missing_errors),
        f"errors={missing_errors[:2]}",
    )
    check(
        "negative: Copilot entry without an authorization note fails matrix validation",
        any("copilot-internal-user-probe" in error and "authorization" in error for error in copilot_errors),
        f"errors={copilot_errors[:2]}",
    )

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} source-trust validation case(s) failed")
        return 1
    print("PASS: all source-trust validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
