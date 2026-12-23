import copy
import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from metewright.fairness import validate_fair_share
from metewright.registry import KNOWN_PROBES, PROBE_OPTION_ALIASES, PROBE_OPTION_KEYS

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


def _validate_ship(config):
    if "ship" not in config:
        return
    ship = config["ship"]
    if not isinstance(ship, dict):
        raise ValueError("config ship must be an object")
    endpoint = ship.get("endpoint")
    if endpoint is not None and (not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://"))):
        raise ValueError("config ship.endpoint must be an http(s) URL")
    endpoints = ship.get("endpoints")
    if endpoints is not None and (
        not isinstance(endpoints, list)
        or not endpoints
        or not all(isinstance(e, str) and e.startswith(("http://", "https://")) for e in endpoints)
    ):
        raise ValueError("config ship.endpoints must be a non-empty list of http(s) URLs")
    batch_size = ship.get("batch_size")
    if batch_size is not None and (not isinstance(batch_size, int) or batch_size < 1):
        raise ValueError("config ship.batch_size must be a positive integer")
    token = ship.get("token")
    if token is not None and not isinstance(token, str):
        raise ValueError("config ship.token must be a string")


COMMON_PROBE_OPTION_KEYS = {"node", "harness", "stale_seconds", "timeout", "canary", "canary_max_calls_per_day"}

BILLING_PERIODS = {"weekly", "monthly", "annual", "one_time", "free"}


def validate_plan_billing(plan, path) -> list:
    """Validate an optional plan.billing block; returns error strings.

    `plan` is freeform non-secret metadata — a non-dict plan or one without a
    `billing` key is valid. When `billing` is present it must be an object of
    declared subscription cost fields:

      amount      non-negative number per period (may be omitted when unknown)
      currency    ISO-4217 3-letter code
      period      weekly | monthly | annual | one_time | free
      renews_at   ISO-8601 timestamp of the next billing event
      seat_count  positive integer, seats covered by the billed amount
    """
    if not isinstance(plan, dict) or "billing" not in plan:
        return []
    billing = plan["billing"]
    if billing is None:
        return []
    if not isinstance(billing, dict):
        return [f"{path}.plan.billing must be an object"]
    errors = []
    amount = billing.get("amount")
    if amount is not None and (not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount < 0):
        errors.append(f"{path}.plan.billing.amount must be a non-negative number")
    currency = billing.get("currency")
    if currency is not None and (not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency)):
        errors.append(f"{path}.plan.billing.currency must be a 3-letter ISO-4217 code")
    period = billing.get("period")
    if period is not None and period not in BILLING_PERIODS:
        errors.append(f"{path}.plan.billing.period must be one of {sorted(BILLING_PERIODS)}")
    renews_at = billing.get("renews_at")
    if renews_at is not None:
        parsed = False
        if isinstance(renews_at, str):
            try:
                datetime.fromisoformat(renews_at.replace("Z", "+00:00"))
                parsed = True
            except ValueError:
                parsed = False
        if not parsed:
            errors.append(f"{path}.plan.billing.renews_at must be an ISO-8601 timestamp")
    seat_count = billing.get("seat_count")
    if seat_count is not None and (not isinstance(seat_count, int) or isinstance(seat_count, bool) or seat_count < 1):
        errors.append(f"{path}.plan.billing.seat_count must be a positive integer")
    return errors


def _validate_capabilities(capabilities, path):
    if not isinstance(capabilities, dict):
        raise ValueError(f"{path} must be an object")
    if "context_tokens" in capabilities:
        value = capabilities["context_tokens"]
        if not isinstance(value, int) or value < 1:
            raise ValueError(f"{path}.context_tokens must be a positive integer")
    if "model_tier" in capabilities and capabilities["model_tier"] not in {"light", "medium", "heavy"}:
        raise ValueError(f"{path}.model_tier must be light, medium, or heavy")
    if "max_concurrency" in capabilities:
        value = capabilities["max_concurrency"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{path}.max_concurrency must be a positive integer")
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
        if key in {"stale_seconds", "timeout", "min_free_vram_bytes", "min_free_mem_bytes"}:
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


def _validate_partyline(seat, path):
    partyline = seat.get("partyline")
    if partyline is None:
        return
    partyline_path = f"{path}.partyline"
    if not isinstance(partyline, dict):
        raise ValueError(f"{partyline_path} must be an object")
    if "command" in partyline and (not isinstance(partyline["command"], str) or not partyline["command"].strip()):
        raise ValueError(f"{partyline_path}.command must be a non-empty string")
    args = partyline.get("unrestricted_args")
    if args is not None and (not isinstance(args, list) or any(not isinstance(arg, str) or not arg for arg in args)):
        raise ValueError(f"{partyline_path}.unrestricted_args must be a list of non-empty strings")


def _validate_workloads(config):
    workloads = config.get("workloads")
    if workloads is None:
        return
    if not isinstance(workloads, dict):
        raise ValueError("config workloads must be an object")
    for name, requirements in workloads.items():
        path = f"config.workloads.{name}"
        if not isinstance(name, str) or not name:
            raise ValueError("config workloads keys must be non-empty strings")
        if not isinstance(requirements, dict):
            raise ValueError(f"{path} must be an object")
        unknown = sorted(set(requirements) - {"model_tier", "min_context_tokens", "features"})
        if unknown:
            raise ValueError(f"{path} unknown field(s): {', '.join(unknown)}")
        if "model_tier" in requirements and requirements["model_tier"] not in {"light", "medium", "heavy"}:
            raise ValueError(f"{path}.model_tier must be light, medium, or heavy")
        if "min_context_tokens" in requirements:
            value = requirements["min_context_tokens"]
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{path}.min_context_tokens must be a positive integer")
        if "features" in requirements:
            features = requirements["features"]
            if not isinstance(features, list) or not all(isinstance(item, str) and item for item in features):
                raise ValueError(f"{path}.features must be a list of non-empty strings")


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


def _validate_store(config):
    if "store" not in config:
        return
    store = config["store"]
    if not isinstance(store, dict):
        raise ValueError("config store must be an object")
    backend = store.get("backend", "sqlite")
    if backend not in {"sqlite", "postgres"}:
        raise ValueError("config store.backend must be sqlite or postgres")
    if "db_path" in store and (not isinstance(store["db_path"], str) or not store["db_path"]):
        raise ValueError("config store.db_path must be a non-empty string")
    if "dsn" in store and (not isinstance(store["dsn"], str) or not store["dsn"]):
        raise ValueError("config store.dsn must be a non-empty string")
    if backend == "postgres" and not store.get("dsn"):
        raise ValueError("config store.dsn is required for postgres backend")
    if "table_prefix" in store:
        prefix = store["table_prefix"]
        if (
            not isinstance(prefix, str)
            or not prefix
            or not prefix.replace("_", "").isalnum()
            or not prefix[0].isalpha()
        ):
            raise ValueError("config store.table_prefix must be alphanumeric/underscore and start with a letter")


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
    return _validate_config(config)


def _validate_config(config: dict) -> dict:
    """Validate a parsed config document; merges capability_matrix into seats (mutates)."""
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
        _validate_partyline(seat, f"config seats[{index}]")
        for error in validate_plan_billing(seat.get("plan"), f"config seats[{index}]"):
            raise ValueError(error)
        for error in validate_fair_share(seat.get("fair_share"), f"config seats[{index}].fair_share"):
            raise ValueError(error)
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
    _validate_workloads(config)
    _validate_service(config)
    _validate_retention(config)
    _validate_ship(config)
    _validate_store(config)
    secret_error = _contains_secretish_key(config)
    if secret_error:
        raise ValueError(secret_error)
    return config


def validate_config_document(document) -> dict:
    """Validate an in-memory config payload; returns a normalized deep copy.

    The copy has capability_matrix entries merged into each seat's
    capabilities — the same normalization load_config applies on read — so the
    caller's document is left untouched.
    """
    return _validate_config(copy.deepcopy(document))


def save_config(path: str, document) -> dict:
    """Validate then atomically persist a config document; return the normalized copy.

    The operator's document is written verbatim (validated first): the file
    keeps capability_matrix separate rather than the merged runtime form. The
    previous file is copied to ``<name>.bak`` and the new file lands via a
    same-directory temp + rename so a crash cannot leave a torn config.
    """
    normalized = validate_config_document(document)
    config_path = Path(path).expanduser()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists():
        shutil.copy2(config_path, config_path.with_name(config_path.name + ".bak"))
    temp_path = config_path.with_name(config_path.name + ".tmp")
    temp_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temp_path, config_path)
    return normalized


def _path_writable(path: Path) -> bool:
    if path.exists():
        return os.access(path, os.W_OK)
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return os.access(parent, os.W_OK)


def config_document(path: str | None) -> dict:
    """Read-side projection of the config file for the HTTP API.

    Returns the raw on-disk document (never the capability_matrix-merged
    runtime copy). A file that fails to parse or contains a secret-like key is
    reported via ``error`` with ``config`` null rather than served.
    """
    config_path = Path(path).expanduser() if path else Path.home() / ".metewright" / "config.json"
    document = {
        "schema_version": "metewright.config-document.v1",
        "path": str(config_path),
        "exists": config_path.exists(),
        "writable": _path_writable(config_path),
        "config": None,
        "error": None,
    }
    if not config_path.exists():
        document["config"] = {"schema_version": "metewright.config.v1", "seats": []}
        return document
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        document["error"] = f"cannot parse config: {exc}"
        return document
    secret_error = _contains_secretish_key(raw)
    if secret_error:
        document["error"] = secret_error
        return document
    document["config"] = raw
    try:
        validate_config_document(raw)
    except ValueError as exc:
        document["error"] = f"config invalid: {exc}"
    return document
