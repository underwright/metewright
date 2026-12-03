#!/usr/bin/env python3
import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from jsonschema import Draft202012Validator
except ImportError:
    print("FAIL missing dependency: install jsonschema (see requirements-dev.txt)")
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA = ROOT / "schemas" / "snapshot.schema.json"
EXAMPLES = ROOT / "examples" / "snapshots"


@dataclass(frozen=True)
class Case:
    label: str
    path: Path
    expect_valid: bool


SELFTEST_CASES = [
    Case("positive: complete constrained snapshot is valid", EXAMPLES / "valid-claude-work.json", True),
    Case(
        "positive: cold-start unknown snapshot is valid without fabricated facts",
        EXAMPLES / "valid-cold-start-unknown.json",
        True,
    ),
    Case("negative: missing provenance is rejected", EXAMPLES / "invalid-missing-provenance.json", False),
    Case(
        "negative: unknown must be null/structured, not an unknown timestamp sentinel",
        EXAMPLES / "invalid-unknown-sentinel.json",
        False,
    ),
    Case("negative: stale_after cannot precede observed_at", EXAMPLES / "invalid-stale-before-observed.json", False),
    Case("negative: non-ISO window duration is rejected", EXAMPLES / "invalid-window-duration.json", False),
]


RFC3339_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not RFC3339_DATETIME.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def ordering_error(path: str, start: Any, end: Any, start_name: str, end_name: str) -> str | None:
    start_dt = parse_time(start)
    end_dt = parse_time(end)
    if start_dt is not None and end_dt is not None and end_dt < start_dt:
        return f"{path}: {end_name} precedes {start_name}"
    return None


def require_datetime(errors: list[str], path: str, value: Any, required: bool = True) -> None:
    if value is None and not required:
        return
    if parse_time(value) is None:
        errors.append(f"{path}: expected RFC 3339 date-time or null when explicitly optional")


def semantic_errors(instance: dict[str, Any]) -> list[str]:
    errors = []
    datetime_fields = [
        ("state.observed_at", instance.get("state", {}).get("observed_at"), True),
        ("state.stale_after", instance.get("state", {}).get("stale_after"), True),
        ("reset_at.value", instance.get("reset_at", {}).get("value"), False),
        ("reset_at.observed_at", instance.get("reset_at", {}).get("observed_at"), True),
        ("reset_at.stale_after", instance.get("reset_at", {}).get("stale_after"), True),
        ("snapshot.observed_at", instance.get("observed_at"), True),
        ("snapshot.stale_after", instance.get("stale_after"), True),
    ]
    prediction_value = instance.get("prediction")
    if isinstance(prediction_value, dict):
        datetime_fields.extend(
            [
                ("prediction.exhausted_at", prediction_value.get("exhausted_at"), False),
                ("prediction.generated_at", prediction_value.get("generated_at"), True),
                ("prediction.valid_until", prediction_value.get("valid_until"), True),
            ]
        )
    for index, signal in enumerate(instance.get("signals", [])):
        if isinstance(signal, dict):
            datetime_fields.extend(
                [
                    (f"signals[{index}].observed_at", signal.get("observed_at"), True),
                    (f"signals[{index}].stale_after", signal.get("stale_after"), True),
                ]
            )
    for path, value, required in datetime_fields:
        require_datetime(errors, path, value, required)
    checks = [
        ("state", instance.get("state", {}), "observed_at", "stale_after"),
        ("reset_at", instance.get("reset_at", {}), "observed_at", "stale_after"),
        ("snapshot", instance, "observed_at", "stale_after"),
    ]
    prediction = instance.get("prediction")
    if isinstance(prediction, dict):
        checks.append(("prediction", prediction, "generated_at", "valid_until"))
    for path, obj, start_name, end_name in checks:
        if isinstance(obj, dict):
            err = ordering_error(path, obj.get(start_name), obj.get(end_name), start_name, end_name)
            if err:
                errors.append(err)
    for index, signal in enumerate(instance.get("signals", [])):
        if isinstance(signal, dict):
            err = ordering_error(
                f"signals[{index}]", signal.get("observed_at"), signal.get("stale_after"), "observed_at", "stale_after"
            )
            if err:
                errors.append(err)
    observed = parse_time(instance.get("observed_at"))
    if observed is not None:
        child_times = []
        for obj in [instance.get("state"), instance.get("reset_at"), *(instance.get("signals") or [])]:
            if isinstance(obj, dict):
                child = parse_time(obj.get("observed_at"))
                if child is not None:
                    child_times.append(child)
        if child_times and observed < max(child_times):
            errors.append("snapshot: observed_at precedes the newest child observation")
    return errors


def load_json(path: Path) -> tuple[Any | None, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, json.JSONDecodeError) as exc:
        return None, str(exc)


def validate_instance(schema: dict[str, Any], instance: Any) -> list[str]:
    validator = Draft202012Validator(schema)
    errors = []
    for error in sorted(validator.iter_errors(instance), key=lambda e: list(e.path)):
        location = "$" + "".join(f".{part}" if isinstance(part, str) else f"[{part}]" for part in error.path)
        errors.append(f"{location}: {error.message}")
    if not errors and isinstance(instance, dict):
        errors.extend(semantic_errors(instance))
    return errors


def validate_file(schema: dict[str, Any], path: Path) -> list[str]:
    instance, load_error = load_json(path)
    if load_error:
        return [f"json: {load_error}"]
    return validate_instance(schema, instance)


def print_result(label: str, valid: bool, errors: list[str], expect_valid: bool | None = None) -> bool:
    expectation_met = valid if expect_valid is None else valid == expect_valid
    status = "PASS" if expectation_met else "FAIL"
    validity = "valid" if valid else "invalid"
    print(f"{status} {label} ({validity})")
    if errors and (not valid or not expectation_met):
        for error in errors[:5]:
            print(f"  - {error}")
        if len(errors) > 5:
            print(f"  - ... {len(errors) - 5} more")
    return expectation_met


def run_selftest(schema: dict[str, Any]) -> bool:
    ok = True
    for case in SELFTEST_CASES:
        errors = validate_file(schema, case.path)
        valid = not errors
        ok = print_result(case.label, valid, errors, case.expect_valid) and ok
    return ok


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate Metewright capacity snapshots")
    parser.add_argument(
        "files", nargs="*", type=Path, help="snapshot JSON files to validate; omit to run positive/negative selftest"
    )
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA, help="snapshot JSON Schema path")
    args = parser.parse_args(argv)

    schema, load_error = load_json(args.schema)
    if load_error:
        print(f"FAIL schema load: {load_error}")
        return 2
    try:
        Draft202012Validator.check_schema(schema)
    except Exception as exc:
        print(f"FAIL schema invalid: {exc}")
        return 2

    if not args.files:
        return 0 if run_selftest(schema) else 1

    ok = True
    for path in args.files:
        errors = validate_file(schema, path)
        ok = print_result(str(path), not errors, errors) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
