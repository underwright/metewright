import json
import re
from datetime import datetime
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker


@lru_cache(maxsize=1)
def observation_schema() -> dict:
    try:
        return json.loads(files("metewright").joinpath("schemas/observation.schema.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        schema_path = Path(__file__).resolve().parents[1] / "schemas" / "observation.schema.json"
        return json.loads(schema_path.read_text(encoding="utf-8"))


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


@lru_cache(maxsize=1)
def _observation_validator() -> Draft202012Validator:
    # Validator construction (schema resolution + format checker wiring) is far
    # more expensive than validation itself and the instance is stateless and
    # reusable, so build it once per process. Callers validating whole journals
    # (metrics replay, ingest bursts) depend on this.
    return Draft202012Validator(observation_schema(), format_checker=FormatChecker())


def validate_observation(document) -> list[str]:
    errors = sorted(_observation_validator().iter_errors(document), key=lambda error: list(error.path))
    messages = [f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors]
    if isinstance(document, dict):
        try:
            observed = parse_time(document.get("observed_at"), "observed_at")
            stale_after = parse_time(document.get("stale_after"), "stale_after")
            if stale_after < observed:
                messages.append("stale_after must be at or after observed_at")
        except ValueError as exc:
            messages.append(str(exc))
    return messages


# --- Resource-demand / outcome contract (gh-188) ---------------------------
#
# Version negotiation: schema_version strings are `metewright.<kind>.v<major>`.
# Within a major, additive fields never break consumers (unknown fields are
# still rejected by the schema unless a later minor admits them — consumers
# pin the major they speak). A document naming this contract kind at an
# unsupported major is refused with the named error UNSUPPORTED_SCHEMA_MAJOR
# so callers can distinguish "upgrade your client" from "malformed document".

SUPPORTED_DEMAND_MAJOR = 1
SUPPORTED_OUTCOME_MAJOR = 1
UNSUPPORTED_SCHEMA_MAJOR = "unsupported_schema_major"
QUALITY_FIELD_REJECTED = "quality_field_rejected"
_SCHEMA_VERSION_RE = re.compile(r"^metewright\.(demand|outcome)\.v(\d+)$")
# Outcome reports carry consumption facts and lifecycle state only. Quality
# judgments stay consumer-side (docs/consumer-integration.md); these field
# names are rejected by name at any depth, on top of the schema's
# additionalProperties: false.
QUALITY_FIELDS = frozenset({"quality", "score", "rating", "grade", "verdict", "judgment", "fit", "rank"})


def _load_schema(name: str) -> dict:
    try:
        return json.loads(files("metewright").joinpath(f"schemas/{name}").read_text(encoding="utf-8"))
    except FileNotFoundError:
        schema_path = Path(__file__).resolve().parents[1] / "schemas" / name
        return json.loads(schema_path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def demand_schema() -> dict:
    return _load_schema("demand.schema.json")


@lru_cache(maxsize=1)
def outcome_schema() -> dict:
    return _load_schema("outcome.schema.json")


def _major_error(document, kind: str, supported: int) -> list[str]:
    """Named refusal when the document is this contract kind at a wrong major."""
    if not isinstance(document, dict):
        return []
    version = document.get("schema_version")
    if not isinstance(version, str):
        return []
    match = _SCHEMA_VERSION_RE.match(version)
    if match and match.group(1) == kind and int(match.group(2)) != supported:
        return [f"{UNSUPPORTED_SCHEMA_MAJOR}: {version!r} (supported: metewright.{kind}.v{supported})"]
    return []


def _validate(document, schema: dict) -> list[str]:
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(document), key=lambda error: list(error.path))
    return [f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors]


def validate_demand(document) -> list[str]:
    named = _major_error(document, "demand", SUPPORTED_DEMAND_MAJOR)
    if named:
        return named
    messages = _validate(document, demand_schema())
    if isinstance(document, dict) and "issued_at" in document:
        try:
            parse_time(document.get("issued_at"), "issued_at")
        except ValueError as exc:
            messages.append(str(exc))
    return messages


def _quality_fields(document, path: str = "") -> list[str]:
    found = []
    if isinstance(document, dict):
        for key, value in document.items():
            key_path = f"{path}/{key}" if path else str(key)
            if str(key).lower() in QUALITY_FIELDS:
                found.append(f"{QUALITY_FIELD_REJECTED}: {key_path}")
            found.extend(_quality_fields(value, key_path))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            found.extend(_quality_fields(value, f"{path}/{index}"))
    return found


def validate_outcome(document) -> list[str]:
    named = _major_error(document, "outcome", SUPPORTED_OUTCOME_MAJOR)
    if named:
        return named
    messages = _quality_fields(document)
    messages.extend(_validate(document, outcome_schema()))
    if isinstance(document, dict) and "reported_at" in document:
        try:
            parse_time(document.get("reported_at"), "reported_at")
        except ValueError as exc:
            messages.append(str(exc))
    return messages


def check_join_key_roundtrip(demand, outcome) -> list[str]:
    """Every join key on the demand must echo unchanged on the outcome."""
    if not isinstance(demand, dict) or not isinstance(outcome, dict):
        return ["join_keys: demand and outcome must be objects"]
    demand_keys = demand.get("join_keys") or {}
    outcome_keys = outcome.get("join_keys") or {}
    messages = []
    for key, value in demand_keys.items():
        if outcome_keys.get(key) != value:
            messages.append(f"join_keys/{key}: outcome must echo demand value {value!r} unchanged")
    demand_id = demand.get("demand_id")
    if outcome.get("demand_id") is not None and demand_id is not None and outcome["demand_id"] != demand_id:
        messages.append("demand_id: outcome demand_id does not match the demand it reconciles")
    return messages
