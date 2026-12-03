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


def _validate_service(config):
    if "service" not in config:
        return
    service = config["service"]
    if not isinstance(service, dict):
        raise ValueError("config service must be an object")
    for field in ["allow_remote", "tls_terminating_proxy"]:
        if field in service and not isinstance(service[field], bool):
            raise ValueError(f"config service.{field} must be a boolean")
    if "host" in service and (not isinstance(service["host"], str) or not service["host"]):
        raise ValueError("config service.host must be a non-empty string")
    if "port" in service:
        if not isinstance(service["port"], int) or not 1 <= service["port"] <= 65535:
            raise ValueError("config service.port must be an integer from 1 through 65535")
    if "auth" in service:
        auth = service["auth"]
        if not isinstance(auth, dict):
            raise ValueError("config service.auth must be an object")
        for field in ["read_env", "write_env"]:
            value = auth.get(field)
            if value is not None:
                if (
                    not isinstance(value, str)
                    or not value
                    or not value.replace("_", "").isalnum()
                    or not value.isupper()
                ):
                    raise ValueError(
                        f"config service.auth.{field} must be an uppercase environment variable name or null"
                    )
        if auth.get("read_env") and not auth.get("write_env"):
            raise ValueError("config service.auth.write_env is required when read_env is configured")
    if service.get("allow_remote"):
        if not service.get("tls_terminating_proxy"):
            raise ValueError("config service.allow_remote requires service.tls_terminating_proxy=true")
        auth = service.get("auth") if isinstance(service.get("auth"), dict) else {}
        if not auth.get("write_env"):
            raise ValueError("config service.allow_remote requires service.auth.write_env")


def _validate_retention(config):
    if "retention" not in config:
        return
    retention = config["retention"]
    if not isinstance(retention, dict):
        raise ValueError("config retention must be an object")
    value = retention.get("max_observation_age_days")
    if value is not None and (not isinstance(value, int) or value < 1):
        raise ValueError("config retention.max_observation_age_days must be a positive integer or null")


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
    _validate_service(config)
    _validate_retention(config)
    secret_error = _contains_secretish_key(config)
    if secret_error:
        raise ValueError(secret_error)
    return config
