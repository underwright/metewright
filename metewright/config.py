import json
from pathlib import Path

SECRETISH_KEYS = {"api_key", "apikey", "cookie", "password", "secret", "token"}


def _contains_secretish_key(value, path="config"):
    if isinstance(value, dict):
        for key, child in value.items():
            lowered = str(key).lower()
            child_path = f"{path}.{key}"
            if any(marker in lowered for marker in SECRETISH_KEYS):
                return f"{child_path}: secret-like keys are forbidden in Metewright config"
            found = _contains_secretish_key(child, child_path)
            if found:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = _contains_secretish_key(child, f"{path}[{index}]")
            if found:
                return found
    return None


def load_config(path: str | None) -> dict:
    if path is None:
        return {"schema_version": "metewright.config.v1", "seats": []}
    config_path = Path(path)
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load config {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError("config root must be an object")
    if config.get("schema_version") != "metewright.config.v1":
        raise ValueError("config schema_version must be metewright.config.v1")
    seats = config.get("seats")
    if not isinstance(seats, list):
        raise ValueError("config seats must be a list")
    for index, seat in enumerate(seats):
        if not isinstance(seat, dict):
            raise ValueError(f"config seats[{index}] must be an object")
        for field in ["provider", "seat"]:
            if not isinstance(seat.get(field), str) or not seat[field]:
                raise ValueError(f"config seats[{index}].{field} must be a non-empty string")
        if "account" in seat and seat["account"] is not None:
            if not isinstance(seat["account"], str) or not seat["account"]:
                raise ValueError(f"config seats[{index}].account must be a non-empty string or null")
    secret_error = _contains_secretish_key(config)
    if secret_error:
        raise ValueError(secret_error)
    return config
