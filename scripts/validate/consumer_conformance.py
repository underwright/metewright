#!/usr/bin/env python3
"""gh-191 validator: consumer integration conformance kit.

POS: the reference adapter passes every clause in the kit against the fake
Metewright. NEG: each mutated adapter in examples/consumers/conformance_mutants.py
fails the clause it was built to violate, and every clause has a mutant (so no
clause can pass vacuously). Synthetic fixtures only (in-process fake on
127.0.0.1); prints PASS/FAIL per check and exits non-zero on any failure.

Requires: python >= 3.10, jsonschema (already a metewright dependency).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONSUMERS = ROOT / "examples" / "consumers"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(CONSUMERS))

from conformance_mutants import MUTANT_CLAIMS  # noqa: E402

from metewright.conformance import CLAUSES, load_factory, run_kit  # noqa: E402

REFERENCE = f"{CONSUMERS / 'conformance_reference.py'}:ReferenceConsumer"
FAILURES = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAILURES
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" - {detail}" if detail and not ok else ""))
    FAILURES += 0 if ok else 1


def main() -> int:
    reference = run_kit(load_factory(REFERENCE))
    failed = [item["clause"] for item in reference["clauses"] if item["verdict"] != "PASS"]
    check(
        f"positive: reference consumer passes all {len(CLAUSES)} clauses",
        reference["verdict"] == "PASS" and reference["passed"] == len(CLAUSES),
        f"failing clauses: {failed}",
    )
    for item in reference["clauses"]:
        if item["verdict"] != "PASS":
            print(f"      {item['clause']}: {item['detail']}")

    uncovered = sorted(set(CLAUSES) - set(MUTANT_CLAIMS.values()))
    check(
        "coverage: every clause has a mutant that claims it",
        not uncovered,
        f"clauses without a mutant: {uncovered}",
    )

    for mutant, clause in sorted(MUTANT_CLAIMS.items()):
        report = run_kit(load_factory(f"{CONSUMERS / 'conformance_mutants.py'}:{mutant}"), clauses=[clause])
        verdict = report["clauses"][0]
        check(
            f"negative: {mutant} fails {clause}",
            verdict["verdict"] == "FAIL",
            f"clause verdict was {verdict['verdict']}: {verdict['detail']}",
        )

    print(f"\nconsumer_conformance: {FAILURES} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
