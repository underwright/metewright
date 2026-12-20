import json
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
