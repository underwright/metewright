#!/usr/bin/env python3
"""gh-188 validator: resource-demand / outcome contract.

POS: every mode example validates; demand->outcome join keys round-trip.
NEG: unknown schema major is refused with the named error; quality-judgment
fields in an outcome are rejected by name. Synthetic fixtures only; exits
non-zero on any failure.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from metewright.validation import (  # noqa: E402
    QUALITY_FIELD_REJECTED,
    UNSUPPORTED_SCHEMA_MAJOR,
    check_join_key_roundtrip,
    validate_demand,
    validate_outcome,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "demand"
FAILURES = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAILURES
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail and not ok else ""))
    FAILURES += 0 if ok else 1


def load(name: str):
    return json.loads((EXAMPLES / name).read_text())


def main() -> int:
    for name in (
        "evidence-only.demand.json",
        "quote-before-dispatch.demand.json",
        "reserve-reconcile.demand.json",
        "local-library.demand.json",
    ):
        check(f"positive: {name} validates", validate_demand(load(name)) == [])
    for name in ("reserve-reconcile.outcome.json", "local-library.outcome.json"):
        check(f"positive: {name} validates", validate_outcome(load(name)) == [])

    demand = load("reserve-reconcile.demand.json")
    outcome = load("reserve-reconcile.outcome.json")
    check("positive: join keys round-trip unchanged", check_join_key_roundtrip(demand, outcome) == [])

    tampered = json.loads(json.dumps(outcome))
    tampered["join_keys"]["attempt_id"] = "attempt-999"
    check("negative: tampered join key detected", check_join_key_roundtrip(demand, tampered) != [])

    future = load("evidence-only.demand.json")
    future["schema_version"] = "metewright.demand.v2"
    errors = validate_demand(future)
    check(
        "negative: unknown schema major refused with named error",
        len(errors) == 1 and errors[0].startswith(UNSUPPORTED_SCHEMA_MAJOR),
        str(errors),
    )

    judged = json.loads(json.dumps(outcome))
    judged["score"] = 0.95
    errors = validate_outcome(judged)
    check(
        "negative: quality-judgment field rejected by name",
        any(e.startswith(QUALITY_FIELD_REJECTED) for e in errors),
        str(errors),
    )

    print(f"\ndemand_contract: {FAILURES} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
