#!/usr/bin/env python3
import json
import sys
from datetime import datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from metewright.derive import derive_state as runtime_derive_state

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schemas" / "observation.schema.json"
OBSERVATIONS_DIR = ROOT / "examples" / "observations"
DERIVATION_DIR = ROOT / "examples" / "derivation"


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def parse_time(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not ISO-8601: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone: {value}")
    return parsed


def validate_document(document, schema):
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(document), key=lambda error: list(error.path))
    messages = [f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors]
    try:
        observed = parse_time(document.get("observed_at"), "observed_at")
        stale_after = parse_time(document.get("stale_after"), "stale_after")
        if stale_after < observed:
            messages.append("stale_after must be at or after observed_at")
    except ValueError as exc:
        messages.append(str(exc))
    return messages


def derive_state(observations, now):
    derived = runtime_derive_state(observations, now)
    return {"state": derived["state"], "reset_at": derived["reset_at"], "basis": derived["basis"]}


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def main():
    schema = load_json(SCHEMA_PATH)
    failures = 0

    positive = [
        OBSERVATIONS_DIR / "valid-quota-usage.json",
        OBSERVATIONS_DIR / "valid-credit-balance.json",
        OBSERVATIONS_DIR / "valid-cost-budget.json",
        *sorted((OBSERVATIONS_DIR / "taxonomy").glob("*.json")),
    ]
    for path in positive:
        errors = validate_document(load_json(path), schema)
        failures += not report(f"positive schema {path.name}", not errors, "; ".join(errors))

    negative = [
        OBSERVATIONS_DIR / "invalid-missing-provenance.json",
        OBSERVATIONS_DIR / "invalid-failure-class.json",
        OBSERVATIONS_DIR / "invalid-stale-before-observed.json",
        OBSERVATIONS_DIR / "invalid-credit-missing-remaining.json",
        OBSERVATIONS_DIR / "invalid-cost-budget-negative-cap.json",
    ]
    for path in negative:
        errors = validate_document(load_json(path), schema)
        failures += not report(
            f"negative schema {path.name}", bool(errors), "was incorrectly accepted" if not errors else ""
        )

    # gh-101: golden ship batch — the cross-repo contract fixture underwright
    # ingests verbatim. Every member must validate against the observation schema.
    batch_path = ROOT / "examples" / "ship" / "golden-observation-batch.json"
    batch = load_json(batch_path)
    batch_ok = batch.get("schema_version") == "metewright.observation-batch.v1" and isinstance(
        batch.get("observations"), list
    )
    failures += not report("ship batch envelope", batch_ok, "" if batch_ok else f"bad envelope: {batch_path.name}")
    invalid = []
    seen_types = set()
    for index, observation in enumerate(batch.get("observations") or []):
        seen_types.add(observation.get("signal", {}).get("type"))
        invalid.extend(f"observation {index}: {error}" for error in validate_document(observation, schema))
    failures += not report("ship batch members schema-valid", not invalid, "; ".join(invalid))
    expected_types = {"quota_usage", "seat_state", "failure_observation", "account_details", "collector_health"}
    missing_types = sorted(expected_types - seen_types)
    failures += not report(
        "ship batch covers all v1 signal types",
        not missing_types,
        "" if not missing_types else f"missing: {missing_types}",
    )

    for path in sorted(DERIVATION_DIR.glob("*.json")):
        fixture = load_json(path)
        invalid = []
        for index, observation in enumerate(fixture["observations"]):
            invalid.extend(f"observation {index}: {error}" for error in validate_document(observation, schema))
        if invalid:
            failures += not report(f"derivation {path.name}", False, "; ".join(invalid))
            continue
        now = parse_time(fixture["now"], "now")
        actual = derive_state(fixture["observations"], now)
        expected = fixture["expect"]
        failures += not report(
            f"derivation {path.name}",
            actual == expected,
            f"expected {expected}, got {actual}" if actual != expected else "",
        )

    if failures:
        print(f"FAIL: {failures} observation validation case(s) failed")
        return 1
    print("PASS: all observation schema and derivation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
