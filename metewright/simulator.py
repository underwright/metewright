"""Deterministic quota simulator and recorded-provider replay (gh-metewright-189).

A replay fixture records provider evidence over time (observations), the seat
config a consumer runs with, and a request trace (availability, pick, and
forecast calls, each with its own injected clock). Replaying it drives the same
store, derive, and api code paths production uses, so allocations, forecasts,
and refusals come out byte-identical across runs. The allocation ids the store
mints are drawn from the fixture's `seed`, never from the OS.

Fixtures are offline and synthetic. They are refused, not silently redacted,
when they carry credential-shaped strings or secret-named fields: a silently
redacted fixture would replay something other than what was captured.
"""

from __future__ import annotations

import json
import random
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy

from metewright import store as store_module
from metewright.api import availability_response, forecast_document, pick_document
from metewright.derive import parse_time
from metewright.security import is_secret_key, redact_text
from metewright.store import ObservationStore
from metewright.validation import validate_observation

FIXTURE_SCHEMA_VERSION = "metewright.simulator-fixture.v1"
REPLAY_SCHEMA_VERSION = "metewright.simulator-replay.v1"
OPS = ("availability", "pick", "forecast")
FIXTURE_KEYS = frozenset(
    {"schema_version", "name", "description", "seed", "config", "observations", "trace", "expected"}
)
STEP_KEYS = frozenset({"id", "at", "op", "args", "depends_on"})


class FixtureError(ValueError):
    """A fixture failed validation; `errors` lists every finding."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def identity_label(provider, account, seat) -> str:
    return f"{provider}/{account or '-'}/{seat}"


def canonical_json(document) -> str:
    """The byte form replay output is compared in: sorted keys, no whitespace."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _redaction_errors(node, path: str) -> list[str]:
    # Findings never echo the offending value: the point is that it must not
    # travel further, including into CI logs.
    if isinstance(node, dict):
        errors = []
        for key, child in node.items():
            child_path = f"{path}/{key}"
            if is_secret_key(key) and child not in (None, "", [], {}):
                errors.append(f"{child_path}: secret-named field carries a value")
            errors.extend(_redaction_errors(child, child_path))
        return errors
    if isinstance(node, list):
        return [error for index, child in enumerate(node) for error in _redaction_errors(child, f"{path}/{index}")]
    if isinstance(node, str) and redact_text(node) != node:
        return [f"{path}: credential-shaped string (metewright.security would redact it)"]
    return []


def _config_errors(config) -> list[str]:
    if not isinstance(config, dict):
        return ["config must be an object"]
    errors = []
    seats = config.get("seats", [])
    if not isinstance(seats, list):
        return ["config.seats must be a list"]
    for index, seat in enumerate(seats):
        if (
            not isinstance(seat, dict)
            or not isinstance(seat.get("provider"), str)
            or not isinstance(seat.get("seat"), str)
        ):
            errors.append(f"config.seats[{index}]: provider and seat are required strings")
    return errors


def _step_errors(index: int, step) -> list[str]:
    where = f"trace[{index}]"
    if not isinstance(step, dict):
        return [f"{where}: must be an object"]
    errors = [f"{where}: unknown keys {sorted(set(step) - STEP_KEYS)}"] if set(step) - STEP_KEYS else []
    if not isinstance(step.get("id"), str) or not step.get("id"):
        errors.append(f"{where}: id must be a non-empty string")
    if step.get("op") not in OPS:
        errors.append(f"{where}: op must be one of {list(OPS)}")
    if not isinstance(step.get("args"), dict):
        errors.append(f"{where}: args must be an object")
    depends_on = step.get("depends_on", [])
    if not isinstance(depends_on, list) or not all(isinstance(item, str) for item in depends_on):
        errors.append(f"{where}: depends_on must be a list of identity labels")
    try:
        parse_time(step.get("at"), f"{where}.at")
    except ValueError as exc:
        errors.append(str(exc))
    return errors


def validate_fixture(fixture) -> list[str]:
    """Every finding for one fixture; an empty list means it is replayable."""
    if not isinstance(fixture, dict):
        return ["fixture must be an object"]
    errors = []
    if set(fixture) - FIXTURE_KEYS:
        errors.append(f"unknown top-level keys {sorted(set(fixture) - FIXTURE_KEYS)}")
    missing = sorted(FIXTURE_KEYS - set(fixture))
    if missing:
        errors.append(f"missing top-level keys {missing}")
    if fixture.get("schema_version") != FIXTURE_SCHEMA_VERSION:
        errors.append(f"schema_version must be {FIXTURE_SCHEMA_VERSION}")
    for field in ("name", "description"):
        if not isinstance(fixture.get(field), str) or not fixture.get(field):
            errors.append(f"{field} must be a non-empty string")
    if not isinstance(fixture.get("seed"), int) or isinstance(fixture.get("seed"), bool):
        errors.append("seed must be an integer")
    errors.extend(_config_errors(fixture.get("config")))
    observations = fixture.get("observations")
    if not isinstance(observations, list):
        errors.append("observations must be a list")
        observations = []
    seen_ids = set()
    for index, observation in enumerate(observations):
        errors.extend(f"observations[{index}]: {message}" for message in validate_observation(observation))
        if isinstance(observation, dict):
            observation_id = observation.get("observation_id")
            if observation_id in seen_ids:
                errors.append(f"observations[{index}]: duplicate observation_id {observation_id}")
            seen_ids.add(observation_id)
    trace = fixture.get("trace")
    step_ids = []
    if not isinstance(trace, list) or not trace:
        errors.append("trace must be a non-empty list")
        trace = []
    for index, step in enumerate(trace):
        errors.extend(_step_errors(index, step))
        if isinstance(step, dict):
            step_ids.append(step.get("id"))
    if len(step_ids) != len(set(step_ids)):
        errors.append("trace step ids must be unique")
    expected = fixture.get("expected")
    if not isinstance(expected, dict):
        errors.append("expected must map every trace step id to its recorded decision")
    elif set(expected) != set(step_ids):
        errors.append(f"expected keys {sorted(expected)} must equal trace step ids {sorted(step_ids)}")
    errors.extend(_redaction_errors(fixture, "$"))
    return errors


class _SeededIds:
    """Stands in for the `uuid` module inside metewright.store (allocation and report ids)."""

    def __init__(self, seed: int):
        self._random = random.Random(seed)

    def uuid4(self) -> uuid.UUID:
        return uuid.UUID(int=self._random.getrandbits(128), version=4)


@contextmanager
def seeded_ids(seed: int) -> Iterator[None]:
    original = store_module.uuid
    store_module.uuid = _SeededIds(seed)
    try:
        yield
    finally:
        store_module.uuid = original


def _run_op(store, config: dict, op: str, args: dict, now):
    if op == "availability":
        return availability_response(store, config, args["provider"], args["seat"], args.get("account"), now)
    if op == "pick":
        return pick_document(store, config, args, now)
    return forecast_document(store, config, args["horizon_seconds"], now)


def project_decision(op: str, output: dict):
    """The recorded-decision view of one output: what a consumer acts on."""
    if op == "availability":
        snapshot = output["snapshot"]
        return {
            "state": snapshot["state"]["value"],
            "reset_at": snapshot["reset_at"]["value"],
            "fresh": output["freshness"]["fresh"],
        }
    if op == "pick":
        ranked = [
            {
                "identity": identity_label(
                    item["identity"]["provider"], item["identity"]["account"], item["identity"]["seat"]
                ),
                "state": item["facts"]["state"],
            }
            for item in output["candidates"]
        ]
        excluded = {
            identity_label(item["identity"]["provider"], item["identity"]["account"], item["identity"]["seat"]): sorted(
                item["reasons"]
            )
            for item in output["excluded"]
        }
        return {
            "ranked": ranked,
            "excluded": excluded,
            "allocation_id": (output.get("lease") or {}).get("allocation_id"),
        }
    return {
        identity_label(seat["identity"]["provider"], seat["identity"]["account"], seat["identity"]["seat"]): {
            "state": seat["facts"]["state"],
            "projected_exhausted_at": seat["inference"]["projected_exhausted_at"],
        }
        for seat in output["seats"]
    }


def replay(fixture: dict) -> dict:
    """Run one validated fixture and return the replay document.

    The result is a pure function of the fixture: `canonical_json(replay(f))`
    is identical on every run, on every host, at every wall-clock time.
    """
    errors = validate_fixture(fixture)
    if errors:
        raise FixtureError(errors)
    fixture = deepcopy(fixture)
    store = ObservationStore(":memory:")
    steps = []
    try:
        with seeded_ids(fixture["seed"]):
            for observation in fixture["observations"]:
                store.ingest(observation)
            for step in fixture["trace"]:
                now = parse_time(step["at"], "trace.at")
                output = _run_op(store, fixture["config"], step["op"], step["args"], now)
                steps.append(
                    {
                        "id": step["id"],
                        "op": step["op"],
                        "at": step["at"],
                        "decision": project_decision(step["op"], output),
                        "output": output,
                    }
                )
    finally:
        store.close()
    return {"schema_version": REPLAY_SCHEMA_VERSION, "name": fixture["name"], "steps": steps}


def decision_mismatches(fixture: dict, document: dict) -> dict[str, dict]:
    """Trace step id -> {expected, actual} for every recorded decision the replay does not reproduce."""
    actual = {step["id"]: step["decision"] for step in document["steps"]}
    mismatches = {}
    for step_id, expected in fixture["expected"].items():
        if actual.get(step_id) != expected:
            mismatches[step_id] = {"expected": expected, "actual": actual.get(step_id)}
    return mismatches


def load_fixture(path) -> dict:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


__all__ = [
    "FIXTURE_SCHEMA_VERSION",
    "FixtureError",
    "REPLAY_SCHEMA_VERSION",
    "canonical_json",
    "decision_mismatches",
    "identity_label",
    "load_fixture",
    "project_decision",
    "replay",
    "seeded_ids",
    "validate_fixture",
]
