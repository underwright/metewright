#!/usr/bin/env python3
"""Validate the deterministic quota simulator and recorded-provider replay (gh-metewright-189).

Requirements: the metewright package importable from this checkout
(`python -m pip install -r requirements-dev.txt`). Offline by construction: no
live providers, no network, and the replays run against an in-memory store.

Positive cases: the starter fixtures validate, replay to their recorded
decisions, replay byte-identically across runs, and do not depend on the wall
clock (checked by pinning the clock far in the past and far in the future).

Negative cases: a flipped approval changes exactly the mapped decisions, a
credential-shaped string and a secret-named field are refused (and never echoed
in findings), a malformed trace op is refused, and a wrong recorded decision is
reported as a mismatch.

Prints one PASS/FAIL line per case and exits non-zero if any case fails.
"""

from __future__ import annotations

import copy
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import metewright.derive as derive  # noqa: E402
from metewright.simulator import (  # noqa: E402
    FixtureError,
    canonical_json,
    decision_mismatches,
    load_fixture,
    replay,
    validate_fixture,
)

FIXTURE_DIR = ROOT / "examples" / "simulator"
STARTER = ("healthy-window", "exhausted-seat", "wrong-identity-probe", "reset-boundary-race", "stale-attestation")

outcomes: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    outcomes.append(ok)
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if not ok and detail:
        line += f": {detail[:600]}"
    print(line)


@contextmanager
def wall_clock(instant: datetime):
    """Pin the clock the derive layer reads when a caller does not inject one."""
    original = derive.utc_now
    derive.utc_now = lambda: instant
    try:
        yield
    finally:
        derive.utc_now = original


def decisions_by_step(fixture: dict) -> dict:
    return {step["id"]: step["decision"] for step in replay(fixture)["steps"]}


def run_positive(fixtures: dict[str, dict]) -> None:
    present = sorted(path.stem for path in FIXTURE_DIR.glob("*.json"))
    check("positive: starter set matches examples/simulator", present == sorted(STARTER), f"found {present}")

    for name, fixture in fixtures.items():
        errors = validate_fixture(fixture)
        check(f"positive: fixture validates [{name}]", not errors, "; ".join(errors))

    for name, fixture in fixtures.items():
        mismatches = decision_mismatches(fixture, replay(fixture))
        check(
            f"positive: replays to recorded decisions [{name}]",
            not mismatches,
            json.dumps(mismatches, sort_keys=True),
        )

    for name, fixture in fixtures.items():
        first = canonical_json(replay(fixture))
        second = canonical_json(replay(fixture))
        check(f"positive: byte-identical across runs [{name}]", first == second)

    early = datetime(1999, 1, 1, tzinfo=timezone.utc)
    late = datetime(2099, 1, 1, tzinfo=timezone.utc)
    for name, fixture in fixtures.items():
        baseline = canonical_json(replay(fixture))
        with wall_clock(early):
            pinned_early = canonical_json(replay(fixture))
        with wall_clock(late):
            pinned_late = canonical_json(replay(fixture))
        check(
            f"positive: independent of wall clock [{name}]",
            pinned_early == baseline == pinned_late,
            "output changed with the wall clock: the replay read a clock it was not given",
        )


def run_negative(base: dict) -> None:
    # A flipped approval: alpha's 5h window is spent, so the alpha decisions move and beta's do not.
    mutated = copy.deepcopy(base)
    observation = next(item for item in mutated["observations"] if item["observation_id"] == "healthy-alpha-1155")
    observation["signal"]["facts"]["used"] = 100
    before = decisions_by_step(base)
    after = decisions_by_step(mutated)
    changed = {step_id for step_id in before if before[step_id] != after[step_id]}
    mapped = {step["id"] for step in base["trace"] if "claude/work/alpha" in step["depends_on"]}
    check(
        "negative: flipped approval changes exactly the mapped decisions",
        changed == mapped and after["availability-alpha"]["state"] == "exhausted",
        f"changed={sorted(changed)} mapped={sorted(mapped)}",
    )

    # Built at runtime so no credential-shaped literal sits in the repository.
    token = "ghp_" + "Q" * 36
    leaking = copy.deepcopy(base)
    leaking["observations"][0]["provenance"]["detail"] = f"collected with {token}"
    errors = validate_fixture(leaking)
    refused = any("credential-shaped" in error for error in errors)
    echoed = any(token in error for error in errors)
    check("negative: credential-shaped string is refused", refused and not echoed, "; ".join(errors))
    try:
        replay(leaking)
        replayed = True
    except FixtureError:
        replayed = False
    check("negative: credential-shaped fixture is not replayed", not replayed)

    secret_field = copy.deepcopy(base)
    secret_field["config"]["seats"][0]["api_key"] = "validation-canary-not-a-credential"
    errors = validate_fixture(secret_field)
    check(
        "negative: secret-named field is refused",
        any("secret-named field" in error for error in errors) and not any("validation-canary" in e for e in errors),
        "; ".join(errors),
    )

    bad_op = copy.deepcopy(base)
    bad_op["trace"][0]["op"] = "delete"
    errors = validate_fixture(bad_op)
    check("negative: unknown trace op is refused", any("op must be one of" in error for error in errors))

    wrong = copy.deepcopy(base)
    wrong["expected"]["availability-alpha"]["state"] = "exhausted"
    mismatches = decision_mismatches(wrong, replay(wrong))
    check(
        "negative: wrong recorded decision is reported",
        set(mismatches) == {"availability-alpha"},
        json.dumps(mismatches, sort_keys=True),
    )


def main() -> int:
    fixtures = {name: load_fixture(FIXTURE_DIR / f"{name}.json") for name in STARTER}
    run_positive(fixtures)
    run_negative(fixtures["healthy-window"])
    failed = outcomes.count(False)
    print(f"RESULT {'PASS' if failed == 0 else 'FAIL'} {len(outcomes) - failed}/{len(outcomes)} cases passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
