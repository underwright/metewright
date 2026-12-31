import hashlib
import math
import re
from datetime import timedelta

from metewright.calibration import DEFAULT_FLOOR_MAPE, calibration_status, load_calibration_artifact
from metewright.config import COMMON_PROBE_OPTION_KEYS, validate_plan_billing
from metewright.derive import (
    CLOCK_SKEW_TOLERANCE,
    METERED_SIGNAL_TYPES,
    capacity_reading,
    derive_state,
    format_time,
    freshness_document,
    group_observations,
    lease_concurrency_observation,
    parse_time,
    rate_limit_summary,
    snapshot_document,
)
from metewright.fairness import assess_consumer, consumer_breakdown, pacing_document, validate_consumer
from metewright.forecast import credit_forecast
from metewright.predict import WINDOW as BURN_WINDOW
from metewright.predict import analyze_burn_rate
from metewright.registry import AGENTS
from metewright.service import max_concurrency_for, seat_concurrency_fallback, seat_config_map
from metewright.source_trust import support_summary
from metewright.store import ANY_ACCOUNT, LeaseUnavailableError

MODEL_TIERS = {"light": 1, "medium": 2, "heavy": 3}
# gh-157: pick requirement -> local_compute fact it is checked against.
COMPUTE_REQUIREMENTS = {"min_vram_bytes": "free_vram_bytes", "min_mem_bytes": "free_mem_bytes"}
DURATION_PATTERN = re.compile(
    r"^(?:(?P<days>\d+(?:\.\d+)?)d)?(?:(?P<hours>\d+(?:\.\d+)?)h)?(?:(?P<minutes>\d+(?:\.\d+)?)m)?$"
)
ISO_DURATION_PATTERN = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def journal_observations(store):
    return [entry["observation"] for entry in store.journal()]


def configured_keys(config):
    return {(seat["provider"], seat.get("account"), seat["seat"]) for seat in config.get("seats", [])}


def all_identity_keys(store, config):
    observed = store.identity_keys()
    seat_configs = seat_config_map(store, config)
    registry_keys = set(seat_configs)
    disabled = {key for key, row in seat_configs.items() if row["disabled"]}
    return sorted(
        (configured_keys(config) | observed | registry_keys) - disabled,
        key=lambda key: (key[0], "" if key[1] is None else key[1], key[2]),
    )


def validate_seat_request(document) -> list:
    """PUT /v1/seats body: {provider, account?, seat, capabilities?, plan?, disabled?}."""
    errors = []
    if not isinstance(document, dict):
        return ["seat request must be an object"]
    for field in ("provider", "seat"):
        value = document.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} is required and must be a non-empty string")
    account = document.get("account")
    if account is not None and not isinstance(account, str):
        errors.append("account must be a string or null")
    for field in ("capabilities", "plan"):
        value = document.get(field)
        if value is not None and not isinstance(value, dict):
            errors.append(f"{field} must be an object")
    errors.extend(validate_plan_billing(document.get("plan"), "seat"))
    if not isinstance(document.get("disabled", False), bool):
        errors.append("disabled must be a boolean")
    return errors


def validate_annotate_request(document) -> list:
    errors = []
    if not isinstance(document, dict):
        return ["annotation request must be an object"]
    if not isinstance(document.get("observation_id"), str) or not document["observation_id"].strip():
        errors.append("observation_id is required and must be a non-empty string")
    if not isinstance(document.get("note"), str) or not document["note"].strip():
        errors.append("note is required and must be a non-empty string")
    return errors


def parse_horizon(value):
    if not isinstance(value, str) or not value:
        raise ValueError("horizon must be a non-empty duration such as 24h or PT24H")
    match = ISO_DURATION_PATTERN.fullmatch(value) or DURATION_PATTERN.fullmatch(value)
    if not match or not any(match.groupdict().values()):
        raise ValueError("horizon must be a duration such as 24h or PT24H")
    parts = {name: float(number) if number else 0.0 for name, number in match.groupdict().items()}
    seconds = (
        parts.get("days", 0.0) * 86400
        + parts.get("hours", 0.0) * 3600
        + parts.get("minutes", 0.0) * 60
        + parts.get("seconds", 0.0)
    )
    if seconds <= 0 or seconds > 30 * 86400:
        raise ValueError("horizon must be positive and no more than 30 days")
    return int(seconds)


def resolve_identity_key(store, config, provider, seat, account):
    if account is not None:
        return (provider, account, seat), None
    matches = [key for key in all_identity_keys(store, config) if key[0] == provider and key[2] == seat]
    accounts = sorted({key[1] for key in matches}, key=lambda item: "" if item is None else item)
    if len(accounts) > 1:
        return None, "seat is ambiguous across accounts; supply account"
    if len(accounts) == 1:
        return (provider, accounts[0], seat), None
    return (provider, None, seat), None


def register_seat(store, config, document):
    """Shared PUT /v1/seats logic: validate + upsert a registry seat.

    Returns (response_document, status_code, error_document)."""
    errors = validate_seat_request(document)
    if errors:
        return None, 400, {"error": "invalid_seat_request", "details": errors}
    existed = (document["provider"], document.get("account"), document["seat"]) in seat_config_map(store, config)
    row = store.upsert_seat(
        document["provider"],
        document.get("account"),
        document["seat"],
        capabilities=document.get("capabilities"),
        plan=document.get("plan"),
    )
    # An explicit disabled flag (true or false) is applied; omitting it keeps the current state.
    if "disabled" in document:
        store.set_seat_disabled(document["provider"], document.get("account"), document["seat"], document["disabled"])
        row["disabled"] = document["disabled"]
    key = (row["provider"], row["account"], row["seat"])
    bound = any(
        (seat["provider"], seat.get("account"), seat["seat"]) == key and seat.get("probes")
        for seat in config.get("seats", [])
    )
    collecting = bound and not row["disabled"]
    if collecting:
        note = None
    else:
        reasons = []
        if row["disabled"]:
            reasons.append("seat is disabled in the registry; collection is paused until re-enabled")
        if not bound:
            reasons.append(
                "no probe bindings in config.json for this seat; registry fields do not "
                "make it collect. Add probes via PUT /v1/config (probe editor) to start collection"
            )
        note = "; ".join(reasons)
    response = {
        "schema_version": "metewright.seat.v1",
        "status": "updated" if existed else "created",
        "identity": {"provider": row["provider"], "account": row["account"], "seat": row["seat"]},
        **{k: row[k] for k in ("capabilities", "plan", "disabled", "created_at", "updated_at")},
        "collecting": collecting,
        "collection_note": note,
    }
    return response, 200 if existed else 201, None


def disable_seat(store, config, provider, seat, account):
    """Shared DELETE /v1/seats/{provider}/{seat} logic.

    Returns (response_document, status_code, error_document)."""
    key, identity_error = resolve_identity_key(store, config, provider, seat, account)
    if identity_error:
        return None, 400, {"error": "ambiguous_seat_account", "detail": identity_error}
    seat_config = seat_config_map(store, config).get(key)
    if seat_config is None and not store.observations_for_identity(*key):
        return None, 404, {"error": "seat_not_found"}
    # Hard delete only for registry-only seats with no journal history;
    # everything else is soft-disabled so history stays queryable.
    has_history = bool(store.observations_for_identity(*key))
    in_config = key in configured_keys(config)
    if not has_history and not in_config and seat_config is not None:
        store.delete_seat(*key)
        return {"schema_version": "metewright.seat-delete.v1", "status": "deleted"}, 200, None
    if seat_config is None or "registry" not in seat_config.get("source", ""):
        store.upsert_seat(key[0], key[1], key[2])
    store.set_seat_disabled(*key, True)
    response = {
        "schema_version": "metewright.seat-delete.v1",
        "status": "disabled",
        "identity": {"provider": key[0], "account": key[1], "seat": key[2]},
    }
    return response, 200, None


def availability_response(store, config, provider, seat, account, now):
    key = (provider, account, seat)
    fallback = seat_concurrency_fallback(store, seat_config_map(store, config).get(key), key, now)
    snapshot = snapshot_document(key, store.observations_for_identity(provider, account, seat), now, fallback)
    return {
        "schema_version": "metewright.availability.v1",
        "generated_at": format_time(now),
        "freshness": freshness_document(snapshot, now),
        "snapshot": snapshot,
    }


def quota_observations(observations):
    return [observation for observation in observations if observation["signal"]["type"] in METERED_SIGNAL_TYPES]


def _currency_unit_matches(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if len(left) == len(right) == 3 and left.isalpha() and right.isalpha():
        return left.lower() == right.lower()
    return left == right


def _unit_matches(reading, unit):
    if reading is None or reading["unit"] is None or unit is None:
        return False
    if reading.get("signal_type") == "cost_budget":
        return _currency_unit_matches(reading["unit"], unit)
    return reading["unit"] == unit


def latest_fresh_quota(observations, now, unit=None):
    candidates = []
    for observation in quota_observations(observations):
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if now <= stale_after:
            candidates.append(observation)
    if not candidates:
        return None
    if unit is not None:
        matching = [item for item in candidates if _unit_matches(capacity_reading(item), unit)]
        if matching:
            candidates = matching
    return sorted(candidates, key=lambda observation: parse_time(observation["observed_at"], "observed_at"))[-1]


def latest_fresh_compute(observations, now, nodes=None):
    """Latest fresh local_compute observation, optionally from one of `nodes`.

    Stale or future-dated (beyond clock-skew tolerance) signals never count:
    a node that stopped reporting has no headroom evidence.
    """
    candidates = []
    for observation in observations:
        if observation["signal"]["type"] != "local_compute":
            continue
        if nodes:
            observer = observation["identity"].get("observer") or {}
            if observer.get("node") not in nodes:
                continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > parse_time(observation["stale_after"], "stale_after"):
            continue
        candidates.append((observed_at, observation.get("observation_id") or "", observation))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[:2])[2]


def compute_exclusions(observations, requirements, now, nodes=None):
    """Exclusion reasons for compute requirements, plus the compute facts used."""
    required = {field: requirements[field] for field in COMPUTE_REQUIREMENTS if field in requirements}
    latest = latest_fresh_compute(observations, now, nodes)
    facts = latest["signal"]["facts"] if latest is not None else None
    compute = None
    if latest is not None:
        compute = {
            "node": (latest["identity"].get("observer") or {}).get("node"),
            "free_vram_bytes": facts.get("free_vram_bytes"),
            "free_mem_bytes": facts.get("free_mem_bytes"),
            "gpu_util": facts.get("gpu_util"),
            "cpu_load": facts.get("cpu_load"),
            "observed_at": latest["observed_at"],
            "stale_after": latest["stale_after"],
        }
    if not required:
        return [], compute
    if latest is None:
        return ["compute_signal_missing_or_stale"], compute
    reasons = []
    for field, minimum in required.items():
        fact = COMPUTE_REQUIREMENTS[field]
        value = facts.get(fact)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            reasons.append(f"{fact}_unknown")
        elif value < minimum:
            reasons.append(f"{fact}_below_requirement")
    return reasons, compute


def _calibration_forecast_config(config):
    """(artifact, floor_mape) when the operator configured forecast calibration.

    Unconfigured forecasts stay byte-identical to the pre-gh-190 shape; the
    quality floor only annotates once an operator opts in with a
    `forecast: {calibration_path, floor_mape}` config section.
    """
    section = config.get("forecast") if isinstance(config, dict) else None
    if not isinstance(section, dict) or not section.get("calibration_path"):
        return None, DEFAULT_FLOOR_MAPE
    artifact, _errors = load_calibration_artifact(section["calibration_path"])
    floor = section.get("floor_mape")
    return artifact, floor if isinstance(floor, (int, float)) else DEFAULT_FLOOR_MAPE


def calibration_response(config):
    """GET /v1/calibration document: the configured artifact, or an honest absence."""
    artifact, floor = _calibration_forecast_config(config)
    section = config.get("forecast") if isinstance(config, dict) else None
    if not isinstance(section, dict) or not section.get("calibration_path"):
        return 404, {"error": "calibration_unavailable", "detail": "no forecast.calibration_path configured"}
    _artifact, errors = load_calibration_artifact(section["calibration_path"])
    if errors:
        return 500, {"error": "calibration_invalid", "detail": errors}
    if artifact is None:
        return 404, {"error": "calibration_unavailable", "detail": "calibration artifact file not found"}
    return 200, {**artifact, "floor_mape": floor}


def forecast_document(store, config, horizon_seconds, now, window_seconds=None):
    calibration_artifact, calibration_floor = _calibration_forecast_config(config)
    calibration_configured = (
        isinstance(config, dict)
        and isinstance(config.get("forecast"), dict)
        and bool(config["forecast"].get("calibration_path"))
    )
    observations = journal_observations(store)
    grouped = group_observations(observations)
    horizon_end = now + timedelta(seconds=horizon_seconds)
    seat_configs = seat_config_map(store, config)
    seats = []
    for key in all_identity_keys(store, config):
        provider, account, seat = key
        seat_observations = grouped.get(key, [])
        derived = derive_state(seat_observations, now)
        latest_quota = latest_fresh_quota(seat_observations, now)
        credit_rows = credit_forecast(seat_observations, now)
        facts = {
            "state": derived["state"],
            "fresh": latest_quota is not None,
            "usage": None,
        }
        if credit_rows:
            facts["credits"] = [
                {
                    "pool": row["pool"],
                    "unit": row["unit"],
                    "remaining": row["remaining"],
                    "expires_at": row["expires_at"],
                    "observed_at": row["observed_at"],
                    "fresh": row["fresh"],
                }
                for row in credit_rows
            ]
        timeline = []
        projected_exhausted_at = None
        burn_rate_per_hour = None
        effective_window = timedelta(seconds=window_seconds) if window_seconds else BURN_WINDOW
        inference_window_seconds = int(effective_window.total_seconds())
        assumptions = []
        confidence = "low"
        if latest_quota is not None:
            reading = capacity_reading(latest_quota)
            used = reading["used"]
            limit = reading["limit"]
            reset_at = reading["reset_at"]
            remaining = limit - used if used is not None and limit is not None else None
            budget = latest_quota["signal"]["type"] == "cost_budget"
            facts["usage"] = {
                **(
                    {"signal_type": latest_quota["signal"]["type"]}
                    if latest_quota["signal"]["type"] != "quota_usage"
                    else {}
                ),
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "unit": reading["unit"],
                "reset_at": reset_at,
                "observed_at": latest_quota["observed_at"],
                "stale_after": latest_quota["stale_after"],
                "provenance": latest_quota["provenance"],
            }
            if reset_at is not None:
                reset_time = parse_time(reset_at, "facts.reset_at")
                if now <= reset_time <= horizon_end:
                    timeline.append(
                        {
                            "at": reset_at,
                            "event": "budget_period_reset" if budget else "quota_window_reset",
                            "type": "fact",
                        }
                    )
            analysis = analyze_burn_rate(seat_observations, now, effective_window)
            assumptions.extend(analysis["assumptions"])
            confidence = analysis["confidence"]
            if analysis["burn_rate_per_second"] is not None:
                burn_rate_per_hour = round(analysis["burn_rate_per_second"] * 3600, 6)
            prediction = analysis["prediction"]
            if prediction is not None:
                projected_exhausted_at = prediction["exhausted_at"]
                if parse_time(projected_exhausted_at, "projected_exhausted_at") <= horizon_end:
                    timeline.append(
                        {
                            "at": projected_exhausted_at,
                            "event": "projected_budget_exhaustion" if budget else "projected_quota_exhaustion",
                            "type": "inference",
                        }
                    )
        else:
            assumptions.append("no fresh quota usage evidence")
        rate = rate_limit_summary(seat_observations, now)
        facts["rate_limit"] = rate
        for window in rate["windows"]:
            if window["status"] == "at_ceiling" and window["reset_at"] is not None:
                if parse_time(window["reset_at"], "rate_limit.reset_at") <= horizon_end:
                    timeline.append({"at": window["reset_at"], "event": "rate_limit_window_reset", "type": "fact"})
        if rate["status"] == "at_ceiling":
            assumptions.append("seat is at a rate-limit ceiling (rate_limit, not quota exhaustion)")
        for credit in credit_rows:
            expires_at = credit.get("expires_at")
            if not isinstance(expires_at, str):
                continue
            try:
                expires_time = parse_time(expires_at, "credit.expires_at")
            except ValueError:
                continue
            if now <= expires_time <= horizon_end:
                timeline.append(
                    {"at": expires_at, "event": "credit_expiry", "type": "fact", "pool": credit.get("pool")}
                )
        timeline.sort(key=lambda item: parse_time(item["at"], "timeline.at"))
        seat_calibration = (
            calibration_status(calibration_artifact, provider, calibration_floor) if calibration_configured else None
        )
        if seat_calibration is not None and seat_calibration["advisory_only"]:
            assumptions.append(f"forecast calibration {seat_calibration['status']} for this provider — advisory only")
        fair_share_block = seat_configs.get(key, {}).get("fair_share")
        pacing = pacing_document(
            latest_quota,
            now,
            burn_rate_per_hour=burn_rate_per_hour,
            block=fair_share_block,
            allocations=(
                store.allocation_documents(now, provider=provider, account=account, seat=seat)
                if fair_share_block is not None
                else None
            ),
        )
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "facts": facts,
                "inference": {
                    "model": "deterministic-burn-rate/v1",
                    "projected_exhausted_at": projected_exhausted_at,
                    "burn_rate_per_hour": burn_rate_per_hour,
                    "confidence": confidence,
                    "window_seconds": inference_window_seconds,
                    "assumptions": assumptions,
                    "credit_evaporation": credit_rows,
                    "pacing": pacing,
                    **(
                        {"advisory_only": seat_calibration["advisory_only"], "calibration": seat_calibration}
                        if seat_calibration is not None
                        else {}
                    ),
                },
                "timeline": timeline,
            }
        )
    return {
        "schema_version": "metewright.forecast.v1",
        "generated_at": format_time(now),
        "horizon_seconds": horizon_seconds,
        "seats": seats,
    }


def validate_pick_request(document):
    errors = []
    if not isinstance(document, dict):
        return ["request root must be an object"]
    allowed_root = {"estimated_cost", "requirements", "constraints", "lease", "consumer"}
    unknown_root = sorted(set(document) - allowed_root)
    if unknown_root:
        errors.append("unknown request field(s): " + ",".join(unknown_root))
    if "consumer" in document:
        errors.extend(validate_consumer(document["consumer"], "consumer"))
    cost = document.get("estimated_cost")
    if cost is not None:
        if not isinstance(cost, dict):
            errors.append("estimated_cost must be an object")
        else:
            unknown_cost = sorted(set(cost) - {"unit", "amount"})
            if unknown_cost:
                errors.append("unknown estimated_cost field(s): " + ",".join(unknown_cost))
            if (
                isinstance(cost.get("amount"), bool)
                or not isinstance(cost.get("amount"), (int, float))
                or not math.isfinite(cost.get("amount", 0))
                or cost.get("amount", 0) <= 0
            ):
                errors.append("estimated_cost.amount must be a positive number")
            if not isinstance(cost.get("unit"), str) or not cost.get("unit"):
                errors.append("estimated_cost.unit must be a non-empty string")
    lease = document.get("lease")
    if lease is not None:
        if not isinstance(lease, dict):
            errors.append("lease must be an object")
        else:
            unknown_lease = sorted(set(lease) - {"ttl_seconds", "harness"})
            if unknown_lease:
                errors.append("unknown lease field(s): " + ",".join(unknown_lease))
            ttl = lease.get("ttl_seconds", 300)
            if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > 86400:
                errors.append("lease.ttl_seconds must be an integer from 1 through 86400")
            if "harness" in lease and (not isinstance(lease["harness"], str) or not lease["harness"]):
                errors.append("lease.harness must be a non-empty string")
    requirements = document.get("requirements", {})
    if not isinstance(requirements, dict):
        errors.append("requirements must be an object")
        requirements = {}
    else:
        allowed_requirements = {"min_context_tokens", "model_tier", "features", *COMPUTE_REQUIREMENTS}
        unknown_requirements = sorted(set(requirements) - allowed_requirements)
        if unknown_requirements:
            errors.append("unknown requirements field(s): " + ",".join(unknown_requirements))
    if "min_context_tokens" in requirements:
        value = requirements["min_context_tokens"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            errors.append("requirements.min_context_tokens must be a positive integer")
    for field in COMPUTE_REQUIREMENTS:
        if field in requirements:
            value = requirements[field]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                errors.append(f"requirements.{field} must be a positive integer")
    if "model_tier" in requirements and requirements["model_tier"] not in MODEL_TIERS:
        errors.append("requirements.model_tier must be light, medium, or heavy")
    if "features" in requirements:
        features = requirements["features"]
        if not isinstance(features, list) or not all(isinstance(item, str) and item for item in features):
            errors.append("requirements.features must be a list of non-empty strings")
        elif len(set(features)) != len(features):
            errors.append("requirements.features must not contain duplicates")
    constraints = document.get("constraints", {})
    if not isinstance(constraints, dict):
        errors.append("constraints must be an object")
    else:
        unknown_constraints = sorted(set(constraints) - {"providers", "exclude_unknown", "nodes", "enforce_fair_share"})
        if unknown_constraints:
            errors.append("unknown constraints field(s): " + ",".join(unknown_constraints))
        if "providers" in constraints:
            providers = constraints["providers"]
            if not isinstance(providers, list) or not all(isinstance(item, str) and item for item in providers):
                errors.append("constraints.providers must be a list of non-empty strings")
            elif len(set(providers)) != len(providers):
                errors.append("constraints.providers must not contain duplicates")
        if "exclude_unknown" in constraints and not isinstance(constraints["exclude_unknown"], bool):
            errors.append("constraints.exclude_unknown must be a boolean")
        if "enforce_fair_share" in constraints and not isinstance(constraints["enforce_fair_share"], bool):
            errors.append("constraints.enforce_fair_share must be a boolean")
        if "nodes" in constraints:
            nodes = constraints["nodes"]
            if not isinstance(nodes, list) or not nodes or not all(isinstance(item, str) and item for item in nodes):
                errors.append("constraints.nodes must be a non-empty list of non-empty strings")
            elif len(set(nodes)) != len(nodes):
                errors.append("constraints.nodes must not contain duplicates")
    return errors


def validate_consumption_report(document):
    errors = []
    if not isinstance(document, dict):
        return ["report root must be an object"]
    allowed = {"unit", "amount", "reported_at"}
    unknown = sorted(set(document) - allowed)
    if unknown:
        errors.append("unknown report field(s): " + ",".join(unknown))
    if not isinstance(document.get("unit"), str) or not document.get("unit"):
        errors.append("unit must be a non-empty string")
    amount = document.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
        errors.append("amount must be a non-negative finite number; zero is valid calibration evidence")
    if "reported_at" in document:
        try:
            parse_time(document["reported_at"], "reported_at")
        except ValueError as exc:
            errors.append(str(exc))
    return errors


# Foreign-provenance capability fit (gh-158). Orchestrators own quality
# evaluation; Metewright only journals the fit/outcome signals they report
# against an allocation_id and lets fresh ones nudge pick ranking. Declared
# seat capabilities stay the hard gate; reported fit never excludes a seat.
CAPABILITY_SIGNAL_TYPE = "capability_signal"
FIT_OUTCOME_SCORES = {"success": 1.0, "partial": 0.5, "failure": 0.0}
FIT_DEFAULT_TTL_SECONDS = 7 * 86400
FIT_MAX_TTL_SECONDS = 90 * 86400
# Max ranking adjustment either way. Smaller than the gap between seat states
# (available 0.7 vs constrained 0.4), so fit reorders peers but cannot lift a
# constrained seat over an available one.
FIT_RANK_WEIGHT = 0.1
FIT_MODEL = "foreign-fit-mean/v1"


def validate_fit_report(document):
    errors = []
    if not isinstance(document, dict):
        return ["report root must be an object"]
    allowed = {"orchestrator", "outcome", "fit", "task_class", "model", "note", "observed_at", "ttl_seconds"}
    unknown = sorted(set(document) - allowed)
    if unknown:
        errors.append("unknown report field(s): " + ",".join(unknown))
    orchestrator = document.get("orchestrator")
    if not isinstance(orchestrator, str) or not orchestrator.strip() or len(orchestrator) > 128:
        errors.append("orchestrator is required: the reporting orchestrator's non-secret id (1-128 chars)")
    if document.get("outcome") not in FIT_OUTCOME_SCORES:
        errors.append("outcome must be one of: " + ", ".join(FIT_OUTCOME_SCORES))
    if "fit" in document:
        fit = document["fit"]
        if isinstance(fit, bool) or not isinstance(fit, (int, float)) or not math.isfinite(fit) or not 0 <= fit <= 1:
            errors.append("fit must be a number from 0 through 1")
    for field, limit in (("task_class", 64), ("model", 128), ("note", 500)):
        if field in document and (
            not isinstance(document[field], str) or not document[field] or len(document[field]) > limit
        ):
            errors.append(f"{field} must be a non-empty string of at most {limit} characters")
    if "observed_at" in document:
        try:
            parse_time(document["observed_at"], "observed_at")
        except ValueError as exc:
            errors.append(str(exc))
    if "ttl_seconds" in document:
        ttl = document["ttl_seconds"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > FIT_MAX_TTL_SECONDS:
            errors.append(f"ttl_seconds must be an integer from 1 through {FIT_MAX_TTL_SECONDS}")
    return errors


def fit_observation(allocation, report, now):
    """Build the journal observation for an orchestrator-reported fit signal.

    Provenance is `inferred` (never a Metewright fact) and names the reporting
    orchestrator; observer is null so the signal never attests topology."""
    lease = allocation["lease"]
    identity = lease["identity"]
    orchestrator = report["orchestrator"].strip()
    observed_at = parse_time(report["observed_at"], "observed_at") if "observed_at" in report else now
    stale_after = observed_at + timedelta(seconds=report.get("ttl_seconds", FIT_DEFAULT_TTL_SECONDS))
    fit = float(report["fit"]) if "fit" in report else FIT_OUTCOME_SCORES[report["outcome"]]
    facts = {
        "allocation_id": lease["allocation_id"],
        "orchestrator": orchestrator,
        "outcome": report["outcome"],
        "fit": fit,
        "harness": lease.get("harness"),
    }
    for field in ("task_class", "model", "note"):
        if field in report:
            facts[field] = report[field]
    digest = hashlib.sha256(
        "|".join(
            [lease["allocation_id"], orchestrator, format_time(observed_at), report["outcome"], repr(fit)]
        ).encode()
    ).hexdigest()[:24]
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-fit-" + digest,
        "idempotency_key": "capability-fit/" + digest,
        "identity": {
            "provider": identity["provider"],
            "account": identity["account"],
            "seat": identity["seat"],
            "observer": None,
        },
        "provenance": {
            "kind": "inferred",
            "source": "orchestrator:" + orchestrator,
            "detail": "foreign-provenance fit signal reported against allocation "
            + lease["allocation_id"]
            + "; Metewright does not evaluate quality",
        },
        "observed_at": format_time(observed_at),
        "stale_after": format_time(stale_after),
        "signal": {"type": CAPABILITY_SIGNAL_TYPE, "unit": None, "window": None, "facts": facts},
    }


def reported_fit_summary(observations, now):
    """Aggregate fresh capability_signal observations for one seat.

    Stale signals (now > stale_after) are listed in `stale_count` only and do
    not contribute to `fit_score`; signals from the future beyond clock-skew
    tolerance are ignored the same way."""
    fresh = []
    stale = 0
    for observation in observations:
        if observation["signal"]["type"] != CAPABILITY_SIGNAL_TYPE:
            continue
        fit = observation["signal"].get("facts", {}).get("fit")
        if isinstance(fit, bool) or not isinstance(fit, (int, float)):
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        if now > parse_time(observation["stale_after"], "stale_after") or observed_at - now > CLOCK_SKEW_TOLERANCE:
            stale += 1
            continue
        fresh.append(observation)
    fresh.sort(key=lambda item: parse_time(item["observed_at"], "observed_at"))
    fit_score = round(sum(item["signal"]["facts"]["fit"] for item in fresh) / len(fresh), 4) if fresh else None
    sources = sorted({item["provenance"]["source"] for item in fresh})
    outcomes = {}
    for item in fresh:
        outcome = item["signal"]["facts"].get("outcome", "unknown")
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {
        "type": "inference",
        "advisory": True,
        "model": FIT_MODEL,
        "provenance": {
            "kind": "foreign",
            "sources": sources,
            "detail": "orchestrator-reported fit/outcome signals; Metewright stores and aggregates, never evaluates",
        },
        "fit_score": fit_score,
        "rank_adjustment": fit_rank_adjustment(fit_score),
        "sample_count": len(fresh),
        "stale_count": stale,
        "outcomes": dict(sorted(outcomes.items())),
        "latest": [
            {
                "observation_id": item["observation_id"],
                "allocation_id": item["signal"]["facts"].get("allocation_id"),
                "outcome": item["signal"]["facts"].get("outcome"),
                "fit": item["signal"]["facts"]["fit"],
                "task_class": item["signal"]["facts"].get("task_class"),
                "provenance": item["provenance"],
                "observed_at": item["observed_at"],
                "stale_after": item["stale_after"],
            }
            for item in fresh[-5:]
        ],
    }


def fit_rank_adjustment(fit_score):
    if fit_score is None:
        return 0.0
    return round(2 * FIT_RANK_WEIGHT * (fit_score - 0.5), 4)


def declared_capabilities_block(seat_config):
    return {
        "type": "fact",
        "provenance": {"kind": "declared", "source": seat_config.get("source", "registry")},
        "capabilities": seat_capabilities(seat_config),
    }


def seat_detail_document(store, seat_config, key, now):
    provider, account, seat = key
    observations = store.observations_for_identity(provider, account, seat)
    return {
        "schema_version": "metewright.seat.v1",
        "identity": {"provider": provider, "account": account, "seat": seat},
        **seat_config,
        "declared_capabilities": declared_capabilities_block(seat_config),
        "reported_fit": reported_fit_summary(observations, now),
    }


def seat_capabilities(seat_config):
    capabilities = seat_config.get("capabilities", {})
    return capabilities if isinstance(capabilities, dict) else {}


def capability_exclusions(capabilities, requirements):
    reasons = []
    required_context = requirements.get("min_context_tokens")
    if required_context is not None and capabilities.get("context_tokens", 0) < required_context:
        reasons.append("context_size_below_requirement")
    required_tier = requirements.get("model_tier")
    if required_tier is not None:
        configured_tier = capabilities.get("model_tier")
        if configured_tier not in MODEL_TIERS or MODEL_TIERS[configured_tier] < MODEL_TIERS[required_tier]:
            reasons.append("model_tier_below_requirement")
    features = set(capabilities.get("features", []))
    missing_features = sorted(set(requirements.get("features", [])) - features)
    if missing_features:
        reasons.append("missing_features:" + ",".join(missing_features))
    return reasons


def reservation_summary(reservations, cost, currency_units=False):
    quantified = 0.0
    unquantified = 0
    for lease in reservations:
        lease_cost = lease.get("estimated_cost")
        lease_unit = lease_cost.get("unit") if lease_cost is not None else None
        if currency_units:
            units_match = _currency_unit_matches(lease_unit, cost["unit"] if cost else None)
        else:
            units_match = cost is not None and lease_unit == cost["unit"]
        if cost is None or lease_cost is None or not units_match:
            unquantified += 1
        else:
            quantified += lease_cost["amount"]
    return {"quantified": quantified, "unquantified": unquantified}


def pick_document(store, config, request, now):
    observations = journal_observations(store)
    grouped = group_observations(observations)
    requirements = request.get("requirements", {})
    constraints = request.get("constraints", {})
    lease_request = request.get("lease")
    consumer = request.get("consumer")
    providers = set(constraints.get("providers", []))
    requested_nodes = set(constraints.get("nodes", []))
    candidates = []
    excluded = []
    seat_configs = seat_config_map(store, config)
    for seat_config in seat_configs.values():
        if seat_config.get("disabled"):
            continue
        key = (seat_config["provider"], seat_config.get("account"), seat_config["seat"])
        provider, account, seat = key
        identity = {"provider": provider, "account": account, "seat": seat}
        if providers and provider not in providers:
            excluded.append({"identity": identity, "reasons": ["provider_excluded_by_constraint"]})
            continue
        capabilities = seat_capabilities(seat_config)
        reasons = capability_exclusions(capabilities, requirements)
        seat_observations = grouped.get(key, [])
        reservations = store.active_lease_reservations(provider, account, seat, now)
        max_concurrency = max_concurrency_for(seat_config)
        fallback = (
            lease_concurrency_observation(key, max_concurrency, len(reservations), now)
            if max_concurrency is not None
            else None
        )
        snapshot = snapshot_document(key, seat_observations, now, fallback)
        derived = {**derive_state(seat_observations, now), "state": snapshot["state"]["value"]}
        concurrency = snapshot["concurrency"]
        freshness = freshness_document(snapshot, now)
        attested_nodes = sorted({item["node"] for item in snapshot["identity"]["topology"]})
        topology_match = bool(requested_nodes & set(attested_nodes))
        if requested_nodes and not topology_match:
            reasons.append("topology_node_not_attested")
        # gh-157: compute requirements compose with constraints.nodes — only a
        # fresh local_compute signal observed on a requested node counts.
        compute_reasons, compute = compute_exclusions(seat_observations, requirements, now, requested_nodes)
        reasons.extend(compute_reasons)
        cost = request.get("estimated_cost")
        latest_quota = latest_fresh_quota(seat_observations, now, cost["unit"] if cost else None)
        latest_reading = capacity_reading(latest_quota) if latest_quota is not None else None
        remaining = None
        cost_fit = "unknown"
        reservation = reservation_summary(
            reservations,
            cost,
            currency_units=latest_reading is not None and latest_reading.get("signal_type") == "cost_budget",
        )
        available_capacity = None
        if latest_reading is not None and cost is not None:
            used, limit = latest_reading["used"], latest_reading["limit"]
            if used is not None and limit is not None and _unit_matches(latest_reading, cost["unit"]):
                remaining = limit - used
                available_capacity = max(0.0, remaining - reservation["quantified"])
                if reservation["unquantified"]:
                    cost_fit = "unknown"
                    if lease_request:
                        reasons.append("active_unquantified_lease_reservation")
                else:
                    cost_fit = "sufficient" if available_capacity >= cost["amount"] else "insufficient"
                    if cost_fit == "insufficient":
                        reasons.append("estimated_cost_exceeds_remaining_capacity")
        if lease_request and concurrency["full"]:
            reasons.append("session_ceiling_reached")
        elif cost is None and lease_request and reservations and max_concurrency is None:
            # Without a declared session ceiling an unquantified lease stays
            # exclusive; with one, session slots are the reserved resource.
            reasons.append("active_lease_reservation")
        if derived["state"] in {"exhausted", "expired", "disabled"}:
            reasons.append("state_" + derived["state"])
        if constraints.get("exclude_unknown") and derived["state"] == "unknown":
            reasons.append("state_unknown_excluded_by_constraint")
        # gh-161: opt-in fair share — only seats with a fair_share block, only for named consumers.
        fair_share = None
        if consumer is not None and seat_config.get("fair_share") is not None:
            fair_share = assess_consumer(
                seat_config["fair_share"],
                consumer,
                store.allocation_documents(now, provider=provider, account=account, seat=seat),
                latest_quota,
                now,
                cost["unit"] if cost else None,
            )
            if fair_share["status"] == "share_consumed" and constraints.get("enforce_fair_share"):
                reasons.append("fair_share_consumed")
        if reasons:
            entry = {"identity": identity, "reasons": reasons}
            # For capacity-driven exclusions, surface when the seat recovers —
            # "no capacity for X" answers need an "until when".
            if derived.get("reset_at") and any(
                reason.startswith("state_") or reason == "estimated_cost_exceeds_remaining_capacity"
                for reason in reasons
            ):
                entry["reset_at"] = derived["reset_at"]
            excluded.append(entry)
            continue
        state_score = {"available": 0.7, "constrained": 0.4, "unknown": 0.2, "disabled": 0.0}[derived["state"]]
        remaining_score = 0.0
        if latest_reading is not None:
            used, limit = latest_reading["used"], latest_reading["limit"]
            if limit and used is not None:
                ratio_base = available_capacity if available_capacity is not None else limit - used
                remaining_ratio = ratio_base / limit
                remaining_score = 0.2 * max(0.0, min(1.0, remaining_ratio))
        freshness_score = 0.1 if freshness["fresh"] else 0.0
        rate = rate_limit_summary(seat_observations, now)
        # A seat at its RPM/TPM ceiling already derives `constrained`; the
        # extra penalty keeps it below a rate-headroom seat even when both are
        # quota-constrained (gh-153). Absent/stale rate evidence is neutral —
        # never scored as headroom.
        rate_penalty = 0.05 if rate["status"] == "at_ceiling" else 0.0
        fit = reported_fit_summary(seat_observations, now)
        score = round(state_score + remaining_score + freshness_score + fit["rank_adjustment"] - rate_penalty, 4)
        confidence = (
            "high"
            if freshness["fresh"] and derived["state"] == "available" and cost_fit == "sufficient"
            else "medium"
            if freshness["fresh"]
            else "low"
        )
        candidate = {
            "identity": identity,
            "score": score,
            "facts": {
                "state": derived["state"],
                "freshness": freshness,
                "capabilities": {
                    "context_tokens": capabilities.get("context_tokens"),
                    "model_tier": capabilities.get("model_tier"),
                    "features": sorted(capabilities.get("features", [])),
                },
                "topology_nodes": attested_nodes,
                "remaining_capacity": remaining,
                "reserved_capacity": reservation["quantified"] if cost else None,
                "active_lease_count": len(reservations),
                "unquantified_active_lease_count": reservation["unquantified"],
                "quota_state": snapshot["quota_state"],
                "strict_evidence": snapshot["strict_evidence"],
                "degraded_sources": snapshot["degraded_sources"],
                "session_headroom": concurrency["session_headroom"],
                "session_limit": concurrency["limit"],
                "session_active": concurrency["active"],
                "capacity_unit": cost["unit"] if cost else None,
                "rate_limit": {
                    "status": rate["status"],
                    "remaining_ratio": rate["remaining_ratio"],
                    "reset_at": rate["reset_at"],
                    "windows": rate["windows"],
                },
                "capacity_signal": latest_quota["signal"]["type"] if latest_quota is not None else None,
                "compute": compute,
            },
            "inference": {
                "advisory": True,
                "confidence": confidence,
                "model": "capability-freshness-v1",
                "available_capacity": available_capacity,
                "reasons": ["capability_fit", "state_" + derived["state"], "cost_fit_" + cost_fit]
                + (["topology_node_attested"] if topology_match else [])
                + (["session_ceiling_reached"] if concurrency["full"] else [])
                + ["rate_limit_" + rate["status"]]
                + (
                    ["reported_fit_" + ("positive" if fit["rank_adjustment"] > 0 else "negative")]
                    if fit["rank_adjustment"]
                    else []
                )
                + (["compute_fit"] if any(field in requirements for field in COMPUTE_REQUIREMENTS) else []),
                "reported_fit": {
                    key: fit[key]
                    for key in (
                        "model",
                        "provenance",
                        "fit_score",
                        "rank_adjustment",
                        "sample_count",
                        "stale_count",
                    )
                },
            },
            "partyline": seat_config.get("partyline"),
        }
        if fair_share is not None:
            candidate["fair_share"] = fair_share
            if fair_share["status"] == "share_consumed":
                candidate["inference"]["reasons"].append("fair_share_consumed_deranked")
        candidates.append(candidate)
    # Seats where the requesting consumer has used its share sort after every
    # other candidate; without fair-share config the key is identical to before.
    # Equal scores: confirmed session headroom beats unknown concurrency (more
    # headroom first); unknown never outranks a confirmed free slot.
    candidates.sort(
        key=lambda item: (
            1 if item.get("fair_share", {}).get("status") == "share_consumed" else 0,
            -item["score"],
            -(item["facts"]["session_headroom"] if item["facts"]["session_headroom"] is not None else -1),
            item["identity"]["provider"],
            item["identity"]["seat"],
        )
    )
    for rank, candidate in enumerate(candidates, start=1):
        candidate["rank"] = rank
    response = {
        "schema_version": "metewright.pick.v1",
        "generated_at": format_time(now),
        "advisory": True,
        "candidates": candidates,
        "excluded": sorted(excluded, key=lambda item: (item["identity"]["provider"], item["identity"]["seat"])),
    }
    if lease_request is not None:
        lease_result = None
        lease_errors = []
        for candidate in candidates:
            identity = candidate["identity"]
            try:
                lease_result = store.issue_lease(
                    identity["provider"],
                    identity.get("account"),
                    identity["seat"],
                    lease_request.get("harness"),
                    request.get("estimated_cost"),
                    lease_request.get("ttl_seconds", 300),
                    now,
                    candidate["facts"]["remaining_capacity"],
                    consumer=consumer,
                    max_concurrency=max_concurrency_for(
                        seat_configs.get((identity["provider"], identity.get("account"), identity["seat"]))
                    ),
                )
            except LeaseUnavailableError as exc:
                lease_errors.append(f"{identity['provider']}/{identity['seat']}: {exc}")
                continue
            candidate["allocation_id"] = lease_result["allocation_id"]
            break
        if lease_result is None:
            lease_result = {
                "schema_version": "metewright.lease.v1",
                "status": "unavailable",
                "allocation_id": None,
                "reason": "; ".join(lease_errors) if lease_errors else "no eligible candidates",
            }
        else:
            lease_result["schema_version"] = "metewright.lease.v1"
        response["lease"] = lease_result
    return response


def allocations_document(store, now, provider=None, account=None, seat=None, consumer=None, status=None) -> dict:
    """GET /v1/allocations: leases + consumption, filterable by seat, consumer, and lease status.

    An omitted ``account`` query parameter does not filter on account."""
    allocations = store.allocation_documents(
        now,
        provider=provider,
        account=ANY_ACCOUNT if account is None else account,
        seat=seat,
        consumer=consumer,
    )
    if status is not None:
        allocations = [item for item in allocations if item["lease"]["status"] == status]
    return {
        "schema_version": "metewright.allocations.v1",
        "generated_at": format_time(now),
        "filters": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "consumer": consumer,
            "status": status,
        },
        "allocations": allocations,
    }


def seat_consumers_document(store, seat_config, key, now):
    """Per-consumer consumption breakdown for a shared seat, or None when no config/attribution exists."""
    provider, account, seat = key
    allocations = store.allocation_documents(now, provider=provider, account=account, seat=seat)
    if seat_config.get("fair_share") is None and not allocations:
        return None
    latest_quota = latest_fresh_quota(store.observations_for_identity(provider, account, seat), now)
    return consumer_breakdown(seat_config.get("fair_share"), allocations, latest_quota, now)


def probes_document() -> dict:
    """Probe manifest for the API/dashboard: names, providers, and allowed option keys."""
    return {
        "schema_version": "metewright.probes.v1",
        "probes": [
            {
                "name": agent["probe"],
                "provider": agent["provider"],
                "harness": agent.get("harness"),
                "option_keys": sorted(set(agent.get("option_keys") or ()) | COMMON_PROBE_OPTION_KEYS),
                "support": support_summary(agent["probe"]),
                "support_class": agent["source_trust"]["decision_class"],
                "verified_at": agent["source_trust"]["verified_at"],
            }
            for agent in AGENTS
        ],
    }


# gh-195: portfolio registry helpers. HTTP transport/auth stays in server.py;
# these functions own validation, scoped visibility, and response shaping.
def register_portfolio_member(store, document, actor_member_id=None):
    from metewright.portfolio import validate_member_request
    from metewright.store import PortfolioConflictError

    errors, normalized = validate_member_request(document)
    if errors:
        return None, 422, {"error": "invalid_portfolio_member", "details": errors}
    existed = store.get_portfolio_member(normalized["tenant_id"], normalized["member_id"]) is not None
    try:
        row = store.upsert_portfolio_member(normalized, actor_member_id=actor_member_id)
    except PortfolioConflictError as exc:
        return None, 409, {"error": "portfolio_member_conflict", "detail": str(exc)}
    response = {
        "schema_version": "metewright.portfolio-member.v1",
        "status": "updated" if existed else "created",
        "member": row,
    }
    return response, 200 if existed else 201, None


def register_portfolio_entitlement(store, document, actor_member_id=None):
    from metewright.portfolio import validate_entitlement_request
    from metewright.store import PortfolioConflictError

    errors, normalized = validate_entitlement_request(document)
    if errors:
        return None, 422, {"error": "invalid_portfolio_entitlement", "details": errors}
    owner = store.get_portfolio_member(normalized["tenant_id"], normalized["owner_member_id"])
    if owner is None:
        return (
            None,
            422,
            {
                "error": "invalid_portfolio_entitlement",
                "details": ["owner_member_id does not identify a registered member in this tenant"],
            },
        )
    if owner.get("status") != "active":
        return (
            None,
            422,
            {
                "error": "invalid_portfolio_entitlement",
                "details": ["owner_member_id is revoked"],
            },
        )
    entitlement_id = normalized["entitlement_id"]
    tenant_id = normalized["tenant_id"]
    existed = store.get_portfolio_entitlement(tenant_id, entitlement_id) is not None
    seat_owner = store.portfolio_entitlement_for_seat(
        tenant_id, normalized["provider"], normalized.get("account"), normalized["seat"]
    )
    if seat_owner is not None and seat_owner.get("entitlement_id") != entitlement_id:
        return (
            None,
            409,
            {
                "error": "portfolio_entitlement_conflict",
                "detail": "provider/account/seat identity is already assigned to another entitlement in this tenant",
            },
        )
    try:
        row = store.upsert_portfolio_entitlement(normalized, actor_member_id=actor_member_id)
    except PortfolioConflictError as exc:
        return None, 409, {"error": "portfolio_entitlement_conflict", "detail": str(exc)}
    response = {
        "schema_version": "metewright.entitlement.v1",
        "status": "updated" if existed else "created",
        "entitlement": row,
    }
    return response, 200 if existed else 201, None


def entitlements_response(store, tenant_id, member_id):
    from metewright.portfolio import visible_entitlements

    members = store.portfolio_members(tenant_id)
    visible = visible_entitlements(store.portfolio_entitlements(tenant_id), members, tenant_id, member_id)
    return {
        "schema_version": "metewright.entitlements.v1",
        "tenant_id": tenant_id,
        "caller_member_id": member_id,
        "count": len(visible),
        "entitlements": visible,
    }


def entitlement_detail_response(store, tenant_id, member_id, entitlement_id):
    from metewright.portfolio import can_read_entitlement

    row = store.get_portfolio_entitlement(tenant_id, entitlement_id)
    if row is None:
        return None
    members = store.portfolio_members(tenant_id)
    if not can_read_entitlement(row, tenant_id, member_id, members):
        # Private entitlements are indistinguishable from absent ones.
        return None
    return {"schema_version": "metewright.entitlement.v1", "entitlement": row}


def revoke_entitlement_response(store, tenant_id, entitlement_id, actor_member_id=None):
    row = store.revoke_portfolio_entitlement(tenant_id, entitlement_id, actor_member_id=actor_member_id)
    if row is None:
        return None, 404, {"error": "entitlement_not_found"}
    return (
        {
            "schema_version": "metewright.entitlement-revocation.v1",
            "status": "revoked",
            "entitlement": row,
        },
        200,
        None,
    )


def portfolio_members_response(store, tenant_id):
    return {
        "schema_version": "metewright.portfolio-members.v1",
        "tenant_id": tenant_id,
        "members": store.portfolio_members(tenant_id),
    }


def portfolio_events_response(store, tenant_id=None):
    return {
        "schema_version": "metewright.portfolio-events.v1",
        "events": store.portfolio_events(tenant_id),
    }


# gh-203: model/provider/harness catalog helpers. HTTP transport/auth stays in
# server.py; validation and overlay semantics live in metewright.model_catalog.
def import_catalog_document(store, document):
    from metewright.model_catalog import validate_catalog_import

    errors, normalized = validate_catalog_import(document)
    if errors:
        return None, 422, {"error": "invalid_model_catalog_import", "details": errors}
    row = store.import_catalog(normalized)
    return row, 200 if row.get("duplicate") else 201, None


def catalog_snapshots_response(store):
    return {
        "schema_version": "metewright.model-catalog-snapshots.v1",
        "snapshots": store.catalog_snapshots(),
    }


def _catalog_snapshot_for_request(store, snapshot_value):
    if snapshot_value in {None, "", "current", "latest"}:
        return store.latest_catalog_snapshot(), None
    snapshot = store.catalog_snapshot(snapshot_value)
    if snapshot is None:
        return None, {"error": "catalog_snapshot_not_found"}
    return snapshot, None


def catalog_candidates_response(
    store, tenant_id, snapshot_value=None, provider=None, harness=None, member_id="default"
):
    from metewright.model_catalog import catalog_list_document, overlay_candidates
    from metewright.portfolio import visible_entitlements

    snapshot, error = _catalog_snapshot_for_request(store, snapshot_value)
    if error is not None:
        return None, 404, error
    if snapshot is None:
        return catalog_list_document(None, []), 200, None
    rows = store.catalog_candidates(snapshot["snapshot_id"])
    if provider is not None:
        rows = [row for row in rows if row.get("provider") == provider]
    if harness is not None:
        rows = [row for row in rows if (row.get("harness") or {}).get("id") == harness]

    members = store.portfolio_members(tenant_id)
    visible = visible_entitlements(store.portfolio_entitlements(tenant_id), members, tenant_id, member_id)

    def entitlement_for_key(entitlement_provider, account, seat):
        if not entitlement_provider:
            return None
        matches = [
            row
            for row in visible
            if row.get("provider") == entitlement_provider
            and row.get("account") == account
            and (seat is None or row.get("seat") == seat)
        ]
        if not matches:
            return None
        # Prefer active evidence when several account-level rows match, but keep
        # revoked evidence visible as explicit not-accessible rather than hiding
        # it as unknown. Exact seat rows are unique in the portfolio registry.
        ordered = sorted(
            matches,
            key=lambda row: (row.get("status") != "active", row.get("entitlement_id") or ""),
        )
        return ordered[0]

    # A named snapshot is a reproducible point-in-time read: only overrides
    # visible when that snapshot was imported apply. The implicit/current view is
    # operational, so newer tenant/org corrections overlay it immediately rather
    # than waiting for the next public catalog refresh.
    historical_snapshot = snapshot_value not in {None, "", "current", "latest"}
    overlaid = overlay_candidates(
        rows,
        entitlement_for_key,
        store.catalog_overrides(tenant_id),
        tenant_id,
        snapshot.get("created_at") if historical_snapshot else None,
    )
    return catalog_list_document(snapshot, overlaid), 200, None


def append_catalog_override_document(store, document, tenant_id=None):
    from metewright.model_catalog import validate_override_request

    errors, normalized = validate_override_request(document)
    if errors:
        return None, 422, {"error": "invalid_model_catalog_override", "details": errors}
    if tenant_id is not None and normalized["tenant_id"] != tenant_id:
        return (
            None,
            403,
            {"error": "catalog_tenant_forbidden", "detail": "override tenant_id must match the caller tenant"},
        )
    known = store.catalog_candidate_exists(normalized["candidate_key"])
    if not known:
        return None, 404, {"error": "catalog_candidate_not_found"}
    row = store.append_catalog_override(normalized)
    return row, 201, None


def catalog_diff_response(store, from_snapshot, to_snapshot):
    from metewright.model_catalog import diff_snapshots

    if not from_snapshot or not to_snapshot:
        return None, 400, {"error": "invalid_catalog_diff", "detail": "from and to snapshots are required"}
    before = store.catalog_snapshot(from_snapshot)
    after = store.catalog_snapshot(to_snapshot)
    if before is None or after is None:
        return None, 404, {"error": "catalog_snapshot_not_found"}
    document = diff_snapshots(
        store.catalog_candidates(from_snapshot),
        store.catalog_candidates(to_snapshot),
        from_snapshot,
        to_snapshot,
    )
    return document, 200, None
