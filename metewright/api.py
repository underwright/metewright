import re
from datetime import timedelta

from metewright.derive import (
    derive_state,
    format_time,
    freshness_document,
    group_observations,
    parse_time,
    snapshot_document,
)

MODEL_TIERS = {"light": 1, "medium": 2, "heavy": 3}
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
    return sorted(configured_keys(config) | observed)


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


def availability_response(store, config, provider, seat, account, now):
    key = (provider, account, seat)
    snapshot = snapshot_document(key, store.observations_for_identity(provider, account, seat), now)
    return {
        "schema_version": "metewright.availability.v1",
        "generated_at": format_time(now),
        "freshness": freshness_document(snapshot, now),
        "snapshot": snapshot,
    }


def quota_observations(observations):
    return [observation for observation in observations if observation["signal"]["type"] == "quota_usage"]


def latest_fresh_quota(observations, now):
    candidates = []
    for observation in quota_observations(observations):
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if now <= stale_after:
            candidates.append(observation)
    if not candidates:
        return None
    return sorted(candidates, key=lambda observation: parse_time(observation["observed_at"], "observed_at"))[-1]


def burn_rate(observations, now, unit=None, window=None):
    usable = []
    for observation in quota_observations(observations):
        signal = observation["signal"]
        if unit is not None and signal.get("unit") != unit:
            continue
        if window is not None and signal.get("window") != window:
            continue
        facts = signal["facts"]
        if facts.get("used") is None:
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        if now - observed_at <= timedelta(hours=6):
            usable.append((observed_at, facts["used"]))
    usable.sort()
    if len(usable) < 2:
        return None
    first_time, first_used = usable[0]
    last_time, last_used = usable[-1]
    elapsed = (last_time - first_time).total_seconds()
    consumed = last_used - first_used
    if elapsed <= 0 or consumed <= 0:
        return None
    return consumed / elapsed


def forecast_document(store, config, horizon_seconds, now):
    observations = journal_observations(store)
    grouped = group_observations(observations)
    horizon_end = now + timedelta(seconds=horizon_seconds)
    seats = []
    for key in all_identity_keys(store, config):
        provider, account, seat = key
        seat_observations = grouped.get(key, [])
        derived = derive_state(seat_observations, now)
        latest_quota = latest_fresh_quota(seat_observations, now)
        facts = {
            "state": derived["state"],
            "fresh": latest_quota is not None,
            "usage": None,
        }
        timeline = []
        projected_exhausted_at = None
        assumptions = []
        confidence = "low"
        if latest_quota is not None:
            quota_facts = latest_quota["signal"]["facts"]
            used = quota_facts.get("used")
            limit = quota_facts.get("limit")
            reset_at = quota_facts.get("reset_at")
            remaining = limit - used if used is not None and limit is not None else None
            facts["usage"] = {
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "unit": latest_quota["signal"].get("unit"),
                "reset_at": reset_at,
                "observed_at": latest_quota["observed_at"],
                "stale_after": latest_quota["stale_after"],
                "provenance": latest_quota["provenance"],
            }
            if reset_at is not None:
                reset_time = parse_time(reset_at, "facts.reset_at")
                if now <= reset_time <= horizon_end:
                    timeline.append({"at": reset_at, "event": "quota_window_reset", "type": "fact"})
            rate = burn_rate(
                seat_observations, now, latest_quota["signal"].get("unit"), latest_quota["signal"].get("window")
            )
            if rate and remaining is not None and remaining > 0:
                projected_time = parse_time(latest_quota["observed_at"], "observed_at") + timedelta(
                    seconds=remaining / rate
                )
                reset_time = parse_time(reset_at, "facts.reset_at") if reset_at is not None else None
                if reset_time is not None and projected_time > reset_time:
                    assumptions.append("current burn rate reaches the window reset before exhaustion")
                elif projected_time <= horizon_end:
                    projected_exhausted_at = format_time(projected_time)
                    timeline.append(
                        {"at": projected_exhausted_at, "event": "projected_quota_exhaustion", "type": "inference"}
                    )
                confidence = "high" if latest_quota["provenance"]["kind"] in {"official-api", "probe"} else "medium"
            elif reset_at is not None:
                confidence = "medium"
                assumptions.append("insufficient burn-rate observations for exhaustion projection")
            else:
                assumptions.append("reset time or burn-rate evidence is incomplete")
        else:
            assumptions.append("no fresh quota usage evidence")
        timeline.sort(key=lambda item: parse_time(item["at"], "timeline.at"))
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "facts": facts,
                "inference": {
                    "model": "burn-rate-v1",
                    "projected_exhausted_at": projected_exhausted_at,
                    "confidence": confidence,
                    "assumptions": assumptions,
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
    allowed_root = {"estimated_cost", "requirements", "constraints"}
    unknown_root = sorted(set(document) - allowed_root)
    if unknown_root:
        errors.append("unknown request field(s): " + ",".join(unknown_root))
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
                or cost.get("amount", 0) <= 0
            ):
                errors.append("estimated_cost.amount must be a positive number")
            if not isinstance(cost.get("unit"), str) or not cost.get("unit"):
                errors.append("estimated_cost.unit must be a non-empty string")
    requirements = document.get("requirements", {})
    if not isinstance(requirements, dict):
        errors.append("requirements must be an object")
        requirements = {}
    else:
        unknown_requirements = sorted(set(requirements) - {"min_context_tokens", "model_tier", "features"})
        if unknown_requirements:
            errors.append("unknown requirements field(s): " + ",".join(unknown_requirements))
    if "min_context_tokens" in requirements:
        value = requirements["min_context_tokens"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            errors.append("requirements.min_context_tokens must be a positive integer")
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
        unknown_constraints = sorted(set(constraints) - {"providers", "exclude_unknown"})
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
    return errors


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


def pick_document(store, config, request, now):
    observations = journal_observations(store)
    grouped = group_observations(observations)
    requirements = request.get("requirements", {})
    constraints = request.get("constraints", {})
    providers = set(constraints.get("providers", []))
    candidates = []
    excluded = []
    for seat_config in config.get("seats", []):
        key = (seat_config["provider"], seat_config.get("account"), seat_config["seat"])
        provider, account, seat = key
        identity = {"provider": provider, "account": account, "seat": seat}
        if providers and provider not in providers:
            excluded.append({"identity": identity, "reasons": ["provider_excluded_by_constraint"]})
            continue
        capabilities = seat_capabilities(seat_config)
        reasons = capability_exclusions(capabilities, requirements)
        seat_observations = grouped.get(key, [])
        derived = derive_state(seat_observations, now)
        snapshot = snapshot_document(key, seat_observations, now)
        freshness = freshness_document(snapshot, now)
        latest_quota = latest_fresh_quota(seat_observations, now)
        remaining = None
        cost_fit = "unknown"
        cost = request.get("estimated_cost")
        if latest_quota is not None and cost is not None:
            facts = latest_quota["signal"]["facts"]
            unit = latest_quota["signal"].get("unit")
            if facts.get("used") is not None and facts.get("limit") is not None and unit == cost["unit"]:
                remaining = facts["limit"] - facts["used"]
                cost_fit = "sufficient" if remaining >= cost["amount"] else "insufficient"
                if cost_fit == "insufficient":
                    reasons.append("estimated_cost_exceeds_remaining_capacity")
        if derived["state"] in {"exhausted", "expired"}:
            reasons.append("state_" + derived["state"])
        if constraints.get("exclude_unknown") and derived["state"] == "unknown":
            reasons.append("state_unknown_excluded_by_constraint")
        if reasons:
            excluded.append({"identity": identity, "reasons": reasons})
            continue
        state_score = {"available": 0.7, "constrained": 0.4, "unknown": 0.2}[derived["state"]]
        remaining_score = 0.0
        if latest_quota is not None:
            facts = latest_quota["signal"]["facts"]
            if facts.get("limit") and facts.get("used") is not None:
                remaining_ratio = (facts["limit"] - facts["used"]) / facts["limit"]
                remaining_score = 0.2 * max(0.0, min(1.0, remaining_ratio))
        freshness_score = 0.1 if freshness["fresh"] else 0.0
        score = round(state_score + remaining_score + freshness_score, 4)
        confidence = (
            "high"
            if freshness["fresh"] and derived["state"] == "available" and cost_fit == "sufficient"
            else "medium"
            if freshness["fresh"]
            else "low"
        )
        candidates.append(
            {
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
                    "remaining_capacity": remaining,
                    "capacity_unit": cost["unit"] if cost else None,
                },
                "inference": {
                    "advisory": True,
                    "confidence": confidence,
                    "model": "capability-freshness-v1",
                    "reasons": ["capability_fit", "state_" + derived["state"], "cost_fit_" + cost_fit],
                },
            }
        )
    candidates.sort(key=lambda item: (-item["score"], item["identity"]["provider"], item["identity"]["seat"]))
    for rank, candidate in enumerate(candidates, start=1):
        candidate["rank"] = rank
    return {
        "schema_version": "metewright.pick.v1",
        "generated_at": format_time(now),
        "advisory": True,
        "candidates": candidates,
        "excluded": sorted(excluded, key=lambda item: (item["identity"]["provider"], item["identity"]["seat"])),
    }
