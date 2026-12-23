from __future__ import annotations

import json
from pathlib import Path

from metewright.validation import (
    QUALITY_FIELD_REJECTED,
    UNSUPPORTED_SCHEMA_MAJOR,
    check_join_key_roundtrip,
    validate_demand,
    validate_outcome,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "demand"
PROVIDER_SPECIFIC_KEYS = {"provider", "account", "seat", "harness", "model"}


def load(name: str):
    return json.loads((EXAMPLES / name).read_text())


def all_keys(document):
    keys = set()
    if isinstance(document, dict):
        for key, value in document.items():
            keys.add(key)
            keys |= all_keys(value)
    elif isinstance(document, list):
        for value in document:
            keys |= all_keys(value)
    return keys


def test_all_mode_examples_validate():
    # All four integration modes from the issue are exercised by examples.
    demands = sorted(EXAMPLES.glob("*.demand.json"))
    assert {p.name for p in demands} == {
        "evidence-only.demand.json",
        "quote-before-dispatch.demand.json",
        "reserve-reconcile.demand.json",
        "local-library.demand.json",
    }
    for path in demands:
        assert validate_demand(json.loads(path.read_text())) == [], path.name
    for path in sorted(EXAMPLES.glob("*.outcome.json")):
        assert validate_outcome(json.loads(path.read_text())) == [], path.name


def test_demand_is_provider_neutral_same_document_two_providers():
    # One demand document must be expressible against any provider: it names
    # no provider/account/seat/harness/model anywhere in the tree.
    for path in sorted(EXAMPLES.glob("*.demand.json")):
        document = json.loads(path.read_text())
        assert all_keys(document) & PROVIDER_SPECIFIC_KEYS == set(), path.name


def test_join_keys_round_trip_and_mismatch_detected():
    demand = load("reserve-reconcile.demand.json")
    outcome = load("reserve-reconcile.outcome.json")
    assert check_join_key_roundtrip(demand, outcome) == []

    tampered = json.loads(json.dumps(outcome))
    tampered["join_keys"]["work_id"] = "work-other"
    errors = check_join_key_roundtrip(demand, tampered)
    assert any("work_id" in e for e in errors)

    dropped = json.loads(json.dumps(outcome))
    dropped["join_keys"].pop("evaluation_id")
    assert check_join_key_roundtrip(demand, dropped) != []


def test_unknown_schema_major_gets_named_error():
    demand = load("evidence-only.demand.json")
    demand["schema_version"] = "metewright.demand.v2"
    errors = validate_demand(demand)
    assert len(errors) == 1 and errors[0].startswith(UNSUPPORTED_SCHEMA_MAJOR)

    outcome = load("local-library.outcome.json")
    outcome["schema_version"] = "metewright.outcome.v99"
    errors = validate_outcome(outcome)
    assert len(errors) == 1 and errors[0].startswith(UNSUPPORTED_SCHEMA_MAJOR)


def test_quality_judgment_fields_rejected_by_name():
    outcome = load("reserve-reconcile.outcome.json")
    for field in ("quality", "score", "verdict"):
        bad = json.loads(json.dumps(outcome))
        bad[field] = 0.9
        errors = validate_outcome(bad)
        assert any(e.startswith(QUALITY_FIELD_REJECTED) for e in errors), field
    nested = json.loads(json.dumps(outcome))
    nested["join_keys"] = {"work_id": "work-43", "attempt_id": "attempt-1", "rating": "good"}
    assert any(e.startswith(QUALITY_FIELD_REJECTED) for e in validate_outcome(nested))


def test_demand_schema_rejects_missing_and_malformed():
    demand = load("quote-before-dispatch.demand.json")
    demand.pop("consumer")
    demand["requirements"]["model_tier"] = "enormous"
    demand["issued_at"] = "not-a-time"
    errors = validate_demand(demand)
    assert any("consumer" in e for e in errors)
    assert any("model_tier" in e for e in errors)
    assert any("issued_at" in e for e in errors)


def test_outcome_requires_allocation_and_terminal_state():
    outcome = load("local-library.outcome.json")
    outcome.pop("allocation_id")
    outcome["terminal_state"] = "succeeded-ish"
    errors = validate_outcome(outcome)
    assert any("allocation_id" in e for e in errors)
    assert any("terminal_state" in e for e in errors)


def test_package_and_repo_schema_copies_match():
    for name in ("demand.schema.json", "outcome.schema.json"):
        assert (ROOT / "schemas" / name).read_text() == (ROOT / "metewright" / "schemas" / name).read_text()
