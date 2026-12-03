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

    positive = [OBSERVATIONS_DIR / "valid-quota-usage.json", *sorted((OBSERVATIONS_DIR / "taxonomy").glob("*.json"))]
    for path in positive:
        errors = validate_document(load_json(path), schema)
        failures += not report(f"positive schema {path.name}", not errors, "; ".join(errors))

    negative = [
        OBSERVATIONS_DIR / "invalid-missing-provenance.json",
        OBSERVATIONS_DIR / "invalid-failure-class.json",
        OBSERVATIONS_DIR / "invalid-stale-before-observed.json",
    ]
    for path in negative:
        errors = validate_document(load_json(path), schema)
        failures += not report(
            f"negative schema {path.name}", bool(errors), "was incorrectly accepted" if not errors else ""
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
