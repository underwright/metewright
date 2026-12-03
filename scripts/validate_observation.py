#!/usr/bin/env python3
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schemas" / "observation.schema.json"
OBSERVATIONS_DIR = ROOT / "examples" / "observations"
DERIVATION_DIR = ROOT / "examples" / "derivation"

FAILURE_STATES = {
    "quota_exhausted": "exhausted",
    "rate_limited": "constrained",
    "billing_or_credits": "expired",
    "auth_expired": "expired",
    "misconfigured": "unknown",
    "provider_error": "unknown",
    "aborted_or_timeout": "unknown",
    "unknown": "unknown",
}
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)

PROVENANCE_PRECEDENCE = {
    "official-api": 5,
    "probe": 4,
    "manual": 3,
    "observed-failure": 2,
    "inferred": 1,
}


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


def observation_state(observation):
    signal = observation["signal"]
    facts = signal.get("facts", {})
    reset_at = facts.get("reset_at")
    if signal["type"] == "quota_usage":
        used = facts.get("used")
        limit = facts.get("limit")
        if used is None or limit is None or limit <= 0:
            return "unknown", reset_at
        if used >= limit:
            return "exhausted", reset_at
        if (limit - used) / limit <= 0.2:
            return "constrained", reset_at
        return "available", reset_at
    if signal["type"] == "failure_observation":
        return FAILURE_STATES[facts["class"]], reset_at
    if signal["type"] == "seat_state":
        return facts["state"], reset_at
    return "unknown", reset_at


def derive_state(observations, now):
    candidates = []
    for observation in observations:
        observed_at = parse_time(observation["observed_at"], "observed_at")
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if observed_at - now > CLOCK_SKEW_TOLERANCE:
            continue
        if now > stale_after:
            continue
        state, reset_at = observation_state(observation)
        if state in {"constrained", "exhausted"} and reset_at is not None:
            if parse_time(reset_at, "facts.reset_at") <= now:
                continue
        effective_observed_at = min(observed_at, now)
        candidates.append(
            {
                "observed_at": effective_observed_at,
                "state": state,
                "reset_at": reset_at,
                "precedence": PROVENANCE_PRECEDENCE[observation["provenance"]["kind"]],
                "basis": observation["provenance"]["kind"],
            }
        )
    if not candidates:
        return {"state": "unknown", "reset_at": None, "basis": None}
    latest = max(item["observed_at"] for item in candidates)
    latest_candidates = [item for item in candidates if item["observed_at"] == latest]
    strongest = max(item["precedence"] for item in latest_candidates)
    strongest_candidates = [item for item in latest_candidates if item["precedence"] == strongest]
    states = {item["state"] for item in strongest_candidates}
    if len(states) != 1:
        return {"state": "unknown", "reset_at": None, "basis": None}
    selected = sorted(strongest_candidates, key=lambda item: item["basis"])[0]
    return {"state": selected["state"], "reset_at": selected["reset_at"], "basis": selected["basis"]}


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
