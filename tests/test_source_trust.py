"""Source-trust matrix, strict labels, and adapter-failure freshness behavior (gh-206)."""

import copy
from datetime import UTC, datetime, timedelta

from metewright.api import probes_document
from metewright.derive import derive_state, snapshot_document
from metewright.probes import PROBES, ProbeResult, health_observation
from metewright.registry import AGENTS
from metewright.source_trust import (
    signal_trust_label,
    strict_evidence_assessment,
    support_summary,
    trust_for_probe,
    validate_source_trust_entry,
)

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def iso(moment):
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def quota(minute, used, source="muse-usage-probe", stale_minutes=15):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-{minute}-{used}",
        "idempotency_key": f"test-source-trust/{minute}/{used}/{source}",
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


def health(minute, status="error", error_class="provider_error", source="muse-usage-probe"):
    row = quota(minute, 0, source)
    row["signal"] = {
        "type": "collector_health",
        "unit": None,
        "window": None,
        "facts": {
            "probe": source,
            "status": status,
            "error_class": error_class,
            "duration_ms": 1,
            "detail": "synthetic",
        },
    }
    return row


def test_every_registered_probe_has_source_trust_matrix_entry():
    assert len(AGENTS) == len(PROBES)
    assert all(isinstance(agent.get("source_trust"), dict) for agent in AGENTS)
    assert all(agent["source_trust"]["verified_at"] for agent in AGENTS)


def test_probes_document_exposes_support_class_and_verification_date():
    rows = probes_document()["probes"]
    assert rows
    assert all(row["support_class"] for row in rows)
    assert all(row["verified_at"] for row in rows)
    copilot = next(row for row in rows if row["name"] == "copilot-internal-user-probe")
    assert copilot["support"]["decision_class"] == "advisory-only"


def test_adapter_failure_degrades_same_source_prior_green_immediately():
    derived = derive_state([quota(0, 10), health(1)], BASE + timedelta(minutes=5))
    assert derived["state"] == "unknown"
    assert derived["degraded_sources"] == ["muse-usage-probe"]


def test_adapter_failure_does_not_erase_evidence_bearing_negative_state():
    derived = derive_state([quota(0, 100), health(1)], BASE + timedelta(minutes=5))
    assert derived["state"] == "exhausted"
    assert derived["degraded_sources"] == []


def test_adapter_failure_does_not_erase_rate_limit_evidence():
    rate = quota(0, 0)
    rate["signal"] = {
        "type": "rate_limit",
        "unit": "requests",
        "window": {"kind": "rolling", "duration": "PT1M"},
        "facts": {"limit": 60, "remaining": 0, "reset_at": iso(BASE + timedelta(minutes=20))},
    }
    derived = derive_state([rate, health(1)], BASE + timedelta(minutes=5))
    assert derived["state"] == "constrained"
    assert derived["degraded_sources"] == []


def test_success_health_alone_does_not_resurrect_prior_green():
    derived = derive_state(
        [quota(0, 10), health(1), health(2, status="ok", error_class=None)],
        BASE + timedelta(minutes=5),
    )
    assert derived["state"] == "unknown"
    assert derived["degraded_sources"] == ["muse-usage-probe"]


def test_success_health_after_adapter_failure_recovers_source():
    derived = derive_state(
        [quota(0, 10), health(1), health(2, status="ok", error_class=None), quota(2, 10)],
        BASE + timedelta(minutes=5),
    )
    assert derived["state"] == "available"
    assert derived["degraded_sources"] == []


def test_snapshot_labels_signal_trust_and_refuses_advisory_strict_evidence():
    rows = [quota(0, 10, source="copilot-internal-user-probe")]
    snapshot = snapshot_document(("p", "a", "s"), rows, BASE + timedelta(minutes=5))
    assert snapshot["signals"][0]["source_trust"]["decision_class"] == "advisory-only"
    assert snapshot["strict_evidence"]["strict_eligible"] is False


def test_strict_evidence_assessment_matrix_classes():
    strict = derive_state([quota(0, 10)], BASE + timedelta(minutes=5))
    assert strict_evidence_assessment(strict["selected"])["strict_eligible"] is True
    advisory = derive_state([quota(0, 10, source="copilot-internal-user-probe")], BASE + timedelta(minutes=5))
    assert strict_evidence_assessment(advisory["selected"])["strict_eligible"] is False
    unregistered = derive_state([quota(0, 10, source="unregistered-probe")], BASE + timedelta(minutes=5))
    assert strict_evidence_assessment(unregistered["selected"])["decision_class"] == "unregistered"


def test_non_probe_provenance_is_never_strict_even_with_registered_source():
    for kind in ("manual", "inferred", "foreign"):
        row = quota(0, 10)
        row["provenance"] = {"kind": kind, "source": "muse-usage-probe"}
        assessment = strict_evidence_assessment(row)
        assert assessment["strict_eligible"] is False
        assert assessment["decision_class"] == "non-probe"


def test_functional_canary_evidence_derives_and_keeps_strict_label():
    row = quota(0, 10)
    row["provenance"] = {"kind": "functional", "source": "muse-usage-probe"}
    derived = derive_state([row], BASE + timedelta(minutes=5))
    assert derived["state"] == "available"
    assert strict_evidence_assessment(derived["selected"])["strict_eligible"] is True


def test_health_observation_is_operational_event_with_support_label():
    probe = PROBES["muse-usage-probe"]()
    event = health_observation(
        {"provider": "p", "seat": "s", "observed_at": iso(BASE), "capture_nonce": "fixed"},
        probe,
        ProbeResult([], "error", "provider_error", "synthetic failure", 3),
    )
    assert event["signal"]["type"] == "collector_health"
    assert event["signal"]["facts"]["support_class"] == "strict-capable"
    assert event["signal"]["facts"]["error_class"] == "provider_error"


def _valid_agent(probe="muse-usage-probe"):
    return copy.deepcopy(next(agent for agent in AGENTS if agent["probe"] == probe))


def test_source_trust_entry_structural_negative_cases():
    missing = _valid_agent()
    missing.pop("source_trust")
    assert "missing source_trust" in validate_source_trust_entry(missing)[0]

    missing_field = _valid_agent()
    del missing_field["source_trust"]["decision_class"]
    assert "missing field" in validate_source_trust_entry(missing_field)[0]

    cases = []

    bad_class = _valid_agent()
    bad_class["source_trust"]["decision_class"] = "authoritative"
    cases.append((bad_class, "unsupported decision_class"))

    bad_scopes = _valid_agent()
    bad_scopes["source_trust"]["scopes"] = []
    cases.append((bad_scopes, "scopes must be a non-empty string list"))

    bad_method = _valid_agent()
    bad_method["source_trust"]["method"] = ""
    cases.append((bad_method, "method must be a non-empty string"))

    bad_fixture_refs = _valid_agent()
    bad_fixture_refs["source_trust"]["fixture_refs"] = ["ok", ""]
    cases.append((bad_fixture_refs, "fixture_refs must be a non-empty string list"))

    bad_date = _valid_agent()
    bad_date["source_trust"]["verified_at"] = "not-a-date"
    cases.append((bad_date, "verified_at must be an ISO date"))

    bad_freshness_shape = _valid_agent()
    bad_freshness_shape["source_trust"]["freshness"] = "900"
    cases.append((bad_freshness_shape, "freshness must be an object"))

    bad_stale = _valid_agent()
    bad_stale["source_trust"]["freshness"]["evidence_stale_seconds"] = 0
    cases.append((bad_stale, "evidence_stale_seconds must be a positive integer"))

    bad_failure_doc = _valid_agent()
    bad_failure_doc["source_trust"]["freshness"]["failed_collection"] = ""
    cases.append((bad_failure_doc, "failed_collection must be documented"))

    bad_scope_coverage = _valid_agent()
    bad_scope_coverage["source_trust"]["freshness"]["scope_stale_seconds"] = {}
    cases.append((bad_scope_coverage, "scope_stale_seconds must cover every declared scope"))

    bad_scope_value = _valid_agent()
    scope = bad_scope_value["source_trust"]["scopes"][0]
    bad_scope_value["source_trust"]["freshness"]["scope_stale_seconds"][scope] = True
    cases.append((bad_scope_value, "scope_stale_seconds values must be positive integers"))

    bad_authorization_shape = _valid_agent()
    bad_authorization_shape["source_trust"]["authorization"] = "operator"
    cases.append((bad_authorization_shape, "authorization must be an object"))

    bad_authorization_note = _valid_agent()
    bad_authorization_note["source_trust"]["authorization"]["note"] = ""
    cases.append((bad_authorization_note, "authorization.note must be documented"))

    bad_stability = _valid_agent()
    bad_stability["source_trust"]["stability"]["fallback"] = ""
    cases.append((bad_stability, "stability.fallback must be documented"))

    bad_copilot = _valid_agent("copilot-internal-user-probe")
    bad_copilot["source_trust"]["authorization"]["note"] = "internal endpoint without review language"
    cases.append((bad_copilot, "must document the authorization review"))

    for agent, expected in cases:
        errors = validate_source_trust_entry(agent)
        assert any(expected in error for error in errors), (expected, errors)


def test_unregistered_and_none_trust_labels_are_explicit_refusals():
    assert trust_for_probe("missing", agents=[]) is None
    summary = support_summary("missing")
    assert summary["decision_class"] == "unregistered"
    assert summary["strict_eligible"] is False
    row = quota(0, 10)
    row["provenance"] = {"kind": "manual", "source": "muse-usage-probe"}
    assert signal_trust_label(row)["decision_class"] == "non-probe"
    assert strict_evidence_assessment(None) == {
        "strict_eligible": False,
        "decision_class": "none",
        "reason": "no selected evidence",
    }
