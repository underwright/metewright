import json
import re
from pathlib import Path

SECRETISH_EXACT_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "client_secret",
    "cookie",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "token",
}
SECRETISH_KEY_SUFFIXES = ("_api_key", "_authorization", "_cookie", "_password", "_private_key", "_token")


def _secretish_key(key) -> bool:
    normalized = re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).lower().replace("-", "_")
    measurement_suffixes = {"count", "used", "limit", "remaining", "total", "totals"}
    parts = normalized.split("_")
    embedded_token = any(
        part == "token" and (index + 1 >= len(parts) or parts[index + 1] not in measurement_suffixes)
        for index, part in enumerate(parts)
    )
    return (
        normalized in SECRETISH_EXACT_KEYS
        or normalized.endswith(SECRETISH_KEY_SUFFIXES)
        or embedded_token
        or "secret" in normalized
    )


def _contains_secretish_key(value, path="config"):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if _secretish_key(key):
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
    for key in ("max_observation_age_days", "health_days", "rollup_days"):
        value = retention.get(key)
        if value is not None and (not isinstance(value, int) or value < 1):
            raise ValueError(f"config retention.{key} must be a positive integer or null")


KNOWN_PROBES = {
    "fixture",
    "antigravity-usage-probe",
    "claude-code-usage-probe",
    "cline-usage-probe",
    "codex-appserver-probe",
    "command-code-usage-probe",
    "copilot-internal-user-probe",
    "cursor-usage-probe",
    "grok-usage-probe",
    "kilo-usage-probe",
    "kimi-usage-probe",
    "muse-usage-probe",
    "opencode-usage-probe",
    "perplexity-usage-probe",
    "qoder-usage-probe",
}
COMMON_PROBE_OPTION_KEYS = {"node", "harness", "stale_seconds", "timeout", "canary", "canary_max_calls_per_day"}
PROBE_OPTION_KEYS = {
    "fixture": {"fixture_file"},
    "antigravity-usage-probe": {"agy_bin", "agy_recorded_response", "bin", "recorded_response"},
    "claude-code-usage-probe": {"claude_config_dir", "claude_recorded_response", "config_dir", "recorded_response"},
    "cline-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "codex-appserver-probe": {"codex_bin", "codex_home", "codex_recorded_response", "bin", "home", "recorded_response"},
    "command-code-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "copilot-internal-user-probe": {"copilot_recorded_response", "auth_env", "recorded_response"},
    "cursor-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "grok-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "kilo-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "kimi-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "muse-usage-probe": {"muse_bin", "muse_recorded_response", "bin", "recorded_response"},
    "opencode-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "perplexity-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
    "qoder-usage-probe": {"bin", "recorded_response", "probe_bin", "probe_recorded_response"},
}
PROBE_OPTION_ALIASES = {
    "antigravity-usage-probe": {"bin": "agy_bin", "recorded_response": "agy_recorded_response"},
    "claude-code-usage-probe": {"config_dir": "claude_config_dir", "recorded_response": "claude_recorded_response"},
    "cline-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "codex-appserver-probe": {"bin": "codex_bin", "home": "codex_home", "recorded_response": "codex_recorded_response"},
    "command-code-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "copilot-internal-user-probe": {"auth_env": "copilot_token_env", "recorded_response": "copilot_recorded_response"},
    "cursor-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "grok-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "kilo-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "kimi-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "muse-usage-probe": {"bin": "muse_bin", "recorded_response": "muse_recorded_response"},
    "opencode-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "perplexity-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
    "qoder-usage-probe": {"bin": "probe_bin", "recorded_response": "probe_recorded_response"},
}


def _validate_capabilities(capabilities, path):
    if not isinstance(capabilities, dict):
        raise ValueError(f"{path} must be an object")
    if "context_tokens" in capabilities:
        value = capabilities["context_tokens"]
        if not isinstance(value, int) or value < 1:
            raise ValueError(f"{path}.context_tokens must be a positive integer")
    if "model_tier" in capabilities and capabilities["model_tier"] not in {"light", "medium", "heavy"}:
        raise ValueError(f"{path}.model_tier must be light, medium, or heavy")
    if "features" in capabilities:
        features = capabilities["features"]
        if not isinstance(features, list) or not all(isinstance(item, str) and item for item in features):
            raise ValueError(f"{path}.features must be a list of non-empty strings")


def _validate_probe_options(name, options, path):
    if not isinstance(options, dict):
        raise ValueError(f"{path}.options must be an object")
    allowed = COMMON_PROBE_OPTION_KEYS | PROBE_OPTION_KEYS[name]
    for key, value in options.items():
        if key not in allowed:
            raise ValueError(f"{path}.options.{key} is not supported for probe {name}")
        if key in {"stale_seconds", "timeout"}:
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{path}.options.{key} must be a positive number")
        elif key == "canary":
            if not isinstance(value, bool):
                raise ValueError(f"{path}.options.canary must be a boolean")
        elif key == "canary_max_calls_per_day":
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{path}.options.canary_max_calls_per_day must be a positive integer")
        elif not isinstance(value, str) or not value:
            raise ValueError(f"{path}.options.{key} must be a non-empty string")
    return options


def normalize_probe_config(probe):
    name = probe["name"]
    options = dict(probe.get("options") or {})
    aliases = PROBE_OPTION_ALIASES.get(name, {})
    normalized = {}
    for key, value in options.items():
        normalized[aliases.get(key, key)] = value
    if probe.get("config_ref") and "config_ref" not in normalized:
        normalized["config_ref"] = probe["config_ref"]
    return normalized


def _validate_probes(seat, path):
    if "probes" not in seat:
        return
    probes = seat["probes"]
    if not isinstance(probes, list) or not probes:
        raise ValueError(f"{path}.probes must be a non-empty list")
    for index, probe in enumerate(probes):
        probe_path = f"{path}.probes[{index}]"
        if not isinstance(probe, dict):
            raise ValueError(f"{probe_path} must be an object")
        name = probe.get("name")
        if name not in KNOWN_PROBES:
            known = ", ".join(sorted(KNOWN_PROBES))
            raise ValueError(f"{probe_path}.name must be one of: {known}")
        if "config_ref" in probe and (not isinstance(probe["config_ref"], str) or not probe["config_ref"]):
            raise ValueError(f"{probe_path}.config_ref must be a non-empty string")
        _validate_probe_options(name, probe.get("options") or {}, probe_path)
        for field in ("stale_seconds", "timeout"):
            if field in probe and (
                not isinstance(probe[field], (int, float)) or isinstance(probe[field], bool) or probe[field] <= 0
            ):
                raise ValueError(f"{probe_path}.{field} must be a positive number")


def _validate_alerts(alerts, path):
    if alerts is None:
        return
    if not isinstance(alerts, dict):
        raise ValueError(f"{path} must be an object")
    if "sinks" in alerts:
        sinks = alerts["sinks"]
        known = {"log", "stdout", "webhook"}
        if not isinstance(sinks, list) or not all(isinstance(s, str) and s in known for s in sinks):
            raise ValueError(f"{path}.sinks must be a list of: log, stdout, webhook")
    if "webhook" in alerts:
        webhook = alerts["webhook"]
        if not isinstance(webhook, dict):
            raise ValueError(f"{path}.webhook must be an object")
        if "url" in webhook and (
            not isinstance(webhook["url"], str) or not webhook["url"].startswith(("http://", "https://"))
        ):
            raise ValueError(f"{path}.webhook.url must be an http(s) URL")
        if "timeout_seconds" in webhook and (
            not isinstance(webhook["timeout_seconds"], (int, float)) or webhook["timeout_seconds"] <= 0
        ):
            raise ValueError(f"{path}.webhook.timeout_seconds must be a positive number")
    if "transitions" in alerts:
        transitions = alerts["transitions"]
        known = {"expired", "exhausted", "disabled", "recovered"}
        if not isinstance(transitions, list) or not all(isinstance(t, str) and t in known for t in transitions):
            raise ValueError(f"{path}.transitions must be a list of: expired, exhausted, disabled, recovered")
    if "cooldown_seconds" in alerts and (
        not isinstance(alerts["cooldown_seconds"], (int, float))
        or isinstance(alerts["cooldown_seconds"], bool)
        or alerts["cooldown_seconds"] < 0
    ):
        raise ValueError(f"{path}.cooldown_seconds must be a non-negative number")


def load_config(path: str | None) -> dict:
    if path is None:
        return {"schema_version": "metewright.config.v1", "seats": []}
    config_path = Path(path).expanduser()
    default_path = Path.home() / ".metewright" / "config.json"
    if config_path == default_path and not config_path.exists():
        return {"schema_version": "metewright.config.v1", "seats": []}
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
        if "model_family" in seat and (not isinstance(seat["model_family"], str) or not seat["model_family"]):
            raise ValueError(f"config seats[{index}].model_family must be a non-empty string")
        for field in ("node", "harness"):
            if field in seat and (not isinstance(seat[field], str) or not seat[field]):
                raise ValueError(f"config seats[{index}].{field} must be a non-empty string")
        _validate_probes(seat, f"config seats[{index}]")
    matrix = config.get("capability_matrix", {})
    if not isinstance(matrix, dict):
        raise ValueError("config capability_matrix must be an object")
    for provider, families in matrix.items():
        if not isinstance(provider, str) or not provider or not isinstance(families, dict):
            raise ValueError("config capability_matrix keys must be providers mapping to family objects")
        for family, capabilities in families.items():
            if not isinstance(family, str) or not family:
                raise ValueError(f"config capability_matrix.{provider} family names must be non-empty strings")
            _validate_capabilities(capabilities, f"config capability_matrix.{provider}.{family}")
    for index, seat in enumerate(seats):
        if "capabilities" in seat:
            _validate_capabilities(seat["capabilities"], f"config seats[{index}].capabilities")
        inherited = matrix.get(seat["provider"], {}).get(seat.get("model_family"), {})
        if inherited:
            seat["capabilities"] = {**inherited, **seat.get("capabilities", {})}
    _validate_alerts(config.get("alerts"), "config.alerts")
    for index, seat in enumerate(seats):
        if "alerts" in seat:
            _validate_alerts(seat["alerts"], f"config seats[{index}].alerts")
    _validate_service(config)
    _validate_retention(config)
    secret_error = _contains_secretish_key(config)
    if secret_error:
        raise ValueError(secret_error)
    return config
