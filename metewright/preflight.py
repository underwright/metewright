"""Deterministic typed-demand preflight (gh-201).

This module answers the paper §5.1 admission question without inventing
provider truth: resolve the canonical pool, reject disabled/ineligible seats,
validate provenance/freshness, evaluate every applicable capacity-class
constraint, and only then rank feasible candidates. It never issues a lease;
the response is a feasibility snapshot, not an allocation.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime

from metewright.api import capability_exclusions, seat_capabilities
from metewright.derive import (
    CLOCK_SKEW_TOLERANCE,
    concurrency_signals,
    format_time,
    lease_concurrency_observation,
    parse_time,
    rate_limit_remaining,
    rate_limit_signal_key,
)
from metewright.evidence import PROVENANCE_PRECEDENCE, capacity_reading, capacity_signal_key, scan_observations
from metewright.resource_identity import (
    evidence_sort_key,
    group_observations_by_resource,
    resolve_seat_key,
    summarize_resolutions,
)
from metewright.service import max_concurrency_for, seat_config_map
from metewright.source_trust import ADAPTER_FAILURE_CLASSES, strict_evidence_assessment, trust_for_probe
from metewright.validation import validate_demand

PREFLIGHT_POLICY_VERSION = "preflight-policy-v1"
PREFLIGHT_SCHEMA_VERSION = "metewright.preflight.v1"
PREFLIGHT_REQUEST_SCHEMA_VERSION = "metewright.preflight-request.v1"
OUTCOMES = {"AVAILABLE", "CONSTRAINED", "WAIT_CAPACITY", "UNKNOWN", "DISABLED", "INELIGIBLE"}
DEMAND_UNITS = {"requests", "credits", "tokens", "usd"}
_OUTCOME_ORDER = {"AVAILABLE": 0, "CONSTRAINED": 1, "WAIT_CAPACITY": 2, "UNKNOWN": 3, "INELIGIBLE": 4, "DISABLED": 5}


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _nonnegative_number(value) -> bool:
    return _number(value) is not None and value >= 0


def _validate_bound(value, path: str, units: set[str], errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{path} must be an object")
        return
    if sorted(value) != ["amount", "unit"]:
        errors.append(f"{path} must contain exactly unit and amount")
    if not isinstance(value.get("unit"), str) or value.get("unit") not in units:
        errors.append(f"{path}.unit is outside the preflight capacity unit scope")
    if not _nonnegative_number(value.get("amount")):
        errors.append(f"{path}.amount must be a non-negative finite number")


def demand_bounds(document: dict) -> tuple[dict, list[str]]:
    """Normalize demand v1 effort/capacity fields to one bound per class."""
    requirements = (document or {}).get("requirements") or {}
    if not isinstance(requirements, dict):
        requirements = {}
    capacity = requirements.get("capacity") or {}
    errors = []
    if not isinstance(capacity, dict):
        errors.append("requirements.capacity must be an object")
        capacity = {}
    subscription = capacity.get("subscription")
    budget = capacity.get("budget")
    effort = requirements.get("effort")
    if effort is not None and not isinstance(effort, dict):
        errors.append("requirements.effort must be an object")
        effort = None
    if effort is not None:
        target = "budget" if effort.get("unit") == "usd" else "subscription"
        existing = budget if target == "budget" else subscription
        if existing is not None and existing != effort:
            errors.append(f"requirements.effort conflicts with requirements.capacity.{target}")
        elif target == "budget":
            budget = effort
        else:
            subscription = effort
    for value, path, units in (
        (subscription, "requirements.capacity.subscription", {"requests", "credits", "tokens"}),
        (budget, "requirements.capacity.budget", {"usd"}),
        (capacity.get("rate"), "requirements.capacity.rate", {"requests", "tokens"}),
    ):
        if value is not None:
            _validate_bound(value, path, units, errors)
    concurrency = capacity.get("concurrency") or {"sessions": 1}
    sessions = concurrency.get("sessions") if isinstance(concurrency, dict) else None
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 1 or sessions > 1024:
        errors.append("requirements.capacity.concurrency.sessions must be an integer from 1 through 1024")
        sessions = 1
    local = capacity.get("local_compute") or {}
    compute = {}
    if isinstance(local, dict):
        for field in ("min_vram_bytes", "min_mem_bytes"):
            if field in local:
                value = local[field]
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    errors.append(f"requirements.capacity.local_compute.{field} must be a positive integer")
                else:
                    compute[field] = value
    elif local:
        errors.append("requirements.capacity.local_compute must be an object")
    return {
        "subscription": subscription,
        "budget": budget,
        "rate": capacity.get("rate"),
        "concurrency": {"sessions": sessions},
        "local_compute": compute,
    }, errors


def validate_preflight_request(document) -> list[str]:
    errors = []
    if not isinstance(document, dict):
        return ["preflight request must be an object"]
    unknown = sorted(set(document) - {"schema_version", "demand", "mode", "candidates", "constraints", "policy"})
    if unknown:
        errors.append("unknown preflight request field(s): " + ",".join(unknown))
    if "schema_version" in document and document["schema_version"] != PREFLIGHT_REQUEST_SCHEMA_VERSION:
        errors.append(f"schema_version must be {PREFLIGHT_REQUEST_SCHEMA_VERSION}")
    mode = document.get("mode", "strict")
    if mode not in {"strict", "advisory"}:
        errors.append("mode must be strict or advisory")
    demand = document.get("demand")
    if not isinstance(demand, dict):
        errors.append("demand is required and must be a metewright.demand.v1 object")
    else:
        errors.extend("demand." + message for message in validate_demand(demand))
        _bounds, bound_errors = demand_bounds(demand)
        errors.extend(bound_errors)
    candidates = document.get("candidates")
    if candidates is not None:
        if not isinstance(candidates, list) or not candidates:
            errors.append("candidates must be a non-empty array when supplied")
        else:
            seen = set()
            for index, item in enumerate(candidates):
                path = f"candidates[{index}]"
                if not isinstance(item, dict):
                    errors.append(f"{path} must be an object")
                    continue
                extra = sorted(set(item) - {"provider", "account", "seat"})
                if extra:
                    errors.append(f"{path} unknown field(s): " + ",".join(extra))
                for field in ("provider", "seat"):
                    if not isinstance(item.get(field), str) or not item[field]:
                        errors.append(f"{path}.{field} must be a non-empty string")
                if item.get("account") is not None and (
                    not isinstance(item.get("account"), str) or not item.get("account")
                ):
                    errors.append(f"{path}.account must be a non-empty string or null")
                identity_types_valid = (
                    isinstance(item.get("provider"), str)
                    and isinstance(item.get("seat"), str)
                    and (
                        item.get("account") is None
                        or bool(isinstance(item.get("account"), str) and item.get("account"))
                    )
                )
                if identity_types_valid:
                    key = (item.get("provider"), item.get("account"), item.get("seat"))
                    if key in seen:
                        errors.append(f"{path} duplicates a candidate identity")
                    seen.add(key)
    constraints = document.get("constraints", {})
    if constraints is not None:
        if not isinstance(constraints, dict):
            errors.append("constraints must be an object")
        else:
            extra = sorted(set(constraints) - {"providers"})
            if extra:
                errors.append("unknown constraints field(s): " + ",".join(extra))
            providers = constraints.get("providers")
            if providers is not None and (
                not isinstance(providers, list)
                or not providers
                or any(not isinstance(item, str) or not item for item in providers)
                or len(set(providers)) != len(providers)
            ):
                errors.append("constraints.providers must be a non-empty duplicate-free list of strings")
    policy = document.get("policy", {})
    if policy is not None:
        if not isinstance(policy, dict):
            errors.append("policy must be an object")
        else:
            extra = sorted(set(policy) - {"safety_margins"})
            if extra:
                errors.append("unknown policy field(s): " + ",".join(extra))
            margins = policy.get("safety_margins", [])
            if not isinstance(margins, list):
                errors.append("policy.safety_margins must be an array")
            else:
                for index, margin in enumerate(margins):
                    _validate_bound(margin, f"policy.safety_margins[{index}]", DEMAND_UNITS, errors)
    return errors


def _fresh(observation: dict, now: datetime) -> bool:
    observed_at = parse_time(observation["observed_at"], "observed_at")
    return observed_at - now <= CLOCK_SKEW_TOLERANCE and now <= parse_time(observation["stale_after"], "stale_after")


def _unit_matches(evidence_unit, demand_unit) -> bool:
    if not isinstance(evidence_unit, str) or not isinstance(demand_unit, str):
        return False
    if demand_unit == "usd":
        return evidence_unit.lower() == "usd"
    return evidence_unit == demand_unit


# Matrix scopes are resource-class specific. A strict-capable subscription
# probe must not silently authorize rate, budget, concurrency, or local-compute
# evidence it is not verified to observe.
_SIGNAL_SCOPE_ALIASES = {
    "quota_usage": {"subscription-quota"},
    "credit_balance": {"subscription-quota", "credit-balance"},
    "cost_budget": {"budget", "monetary-budget", "cost-budget"},
    "rate_limit": {"rate-limit"},
    "concurrency": {"concurrency", "session-concurrency"},
    "local_compute": {"local-compute-capacity"},
}


def _strict_ok(observation: dict, mode: str) -> bool:
    if mode != "strict":
        return True
    provenance = observation.get("provenance") or {}
    # Lease-derived concurrency is Metewright's own coordinated admission
    # state, not a provider-capacity claim; strict mode may use it directly.
    if provenance.get("source") == "metewright-allocations":
        return True
    if not strict_evidence_assessment(observation).get("strict_eligible"):
        return False
    trust = trust_for_probe(provenance.get("source") or "")
    scopes = set((trust or {}).get("scopes") or [])
    required = _SIGNAL_SCOPE_ALIASES.get((observation.get("signal") or {}).get("type"), set())
    return bool(required and scopes & required)


def _provenance_rank(observation: dict) -> int:
    return PROVENANCE_PRECEDENCE.get((observation.get("provenance") or {}).get("kind"), 0)


def _observation_rank(observation: dict):
    return (parse_time(observation["observed_at"], "observed_at"), _provenance_rank(observation))


def _numeric_signature(observation: dict):
    """Same-scope numeric meaning used by conflicting-evidence detection."""
    signal = observation.get("signal") or {}
    facts = signal.get("facts") or {}
    signal_type = signal.get("type")
    if signal_type in {"quota_usage", "cost_budget"}:
        reading = capacity_reading(observation) or {}
        return (
            signal_type,
            reading.get("unit"),
            reading.get("used"),
            reading.get("limit"),
            reading.get("reset_at"),
        )
    if signal_type == "credit_balance":
        return (signal_type, signal.get("unit"), facts.get("remaining"), facts.get("pool"))
    if signal_type == "rate_limit":
        return (
            signal_type,
            signal.get("unit"),
            facts.get("used"),
            facts.get("remaining"),
            facts.get("limit"),
            facts.get("reset_at"),
        )
    if signal_type == "concurrency":
        return (signal_type, facts.get("active"), facts.get("limit"))
    if signal_type == "local_compute":
        return (signal_type, facts.get("free_vram_bytes"), facts.get("free_mem_bytes"))
    return (signal_type, json.dumps(facts, sort_keys=True, default=str))


def _conflicted_keys(observations: list[dict], key_func, signal_types: set[str]) -> set:
    """Capacity keys whose strongest equal-freshness evidence numerically disagrees."""
    grouped = {}
    for observation in observations:
        signal = observation.get("signal") or {}
        if signal.get("type") not in signal_types:
            continue
        try:
            rank = _observation_rank(observation)
        except (KeyError, ValueError):
            continue
        key = key_func(observation)
        grouped.setdefault(key, []).append((rank, _numeric_signature(observation)))
    conflicted = set()
    for key, rows in grouped.items():
        strongest = max(rank for rank, _signature in rows)
        signatures = {signature for rank, signature in rows if rank == strongest}
        if len(signatures) > 1:
            conflicted.add(key)
    return conflicted


def _latest_by_key(observations: list[dict], key_func, signal_type: str) -> list[dict]:
    latest = {}
    for observation in observations:
        signal = observation.get("signal") or {}
        if signal.get("type") != signal_type:
            continue
        key = key_func(signal)
        incumbent = latest.get(key)
        if incumbent is None or evidence_sort_key(observation) >= evidence_sort_key(incumbent):
            latest[key] = observation
    return sorted(latest.values(), key=evidence_sort_key)


def _allocation_docs_by_id(store, leases: list[dict], now) -> dict:
    documents = {}
    for lease in leases:
        allocation_id = lease.get("allocation_id")
        if allocation_id and allocation_id not in documents:
            documents[allocation_id] = store.get_allocation(allocation_id, now)
    return documents


def _adapter_failure_watermarks(observations: list[dict]) -> dict:
    """Latest collector adapter-failure timestamp per probe source.

    A broken collector cannot affirm the older reading it failed to refresh.
    This mirrors derive-state invalidation: evidence at or before the failure
    watermark is degraded; only post-failure evidence from that source can
    support admission again.
    """
    watermarks = {}
    for observation in observations:
        signal = observation.get("signal") or {}
        if signal.get("type") != "collector_health":
            continue
        facts = signal.get("facts") or {}
        if facts.get("status") == "ok" or facts.get("error_class") not in ADAPTER_FAILURE_CLASSES:
            continue
        source = (observation.get("provenance") or {}).get("source") or facts.get("probe")
        if not source:
            continue
        try:
            observed_at = parse_time(observation["observed_at"], "observed_at")
        except (KeyError, ValueError):
            continue
        incumbent = watermarks.get(source)
        if incumbent is None or observed_at >= incumbent:
            watermarks[source] = observed_at
    return watermarks


def _evidence_degraded(observation: dict, watermarks: dict) -> bool:
    source = (observation.get("provenance") or {}).get("source")
    failure_at = watermarks.get(source)
    if failure_at is None:
        return False
    try:
        return parse_time(observation["observed_at"], "observed_at") <= failure_at
    except (KeyError, ValueError):
        return True


def _reported_before(reports: list[dict], unit: str, at: datetime) -> float:
    total = 0.0
    for report in reports:
        if not _unit_matches(report.get("unit"), unit):
            continue
        try:
            reported_at = parse_time(report.get("reported_at"), "reported_at")
        except ValueError:
            continue
        if reported_at <= at:
            total += float(report.get("amount") or 0)
    return total


def _reservation_effect(leases: list[dict], allocation_docs: dict, unit: str, evidence_at: datetime):
    """Outstanding coordinated commitments in `unit` at one evidence timestamp.

    Consumption reported at/before the provider reading is already reflected in
    that reading and is therefore not subtracted again. Consumption after the
    reading remains inside the outstanding lease commitment. This is the
    conservative approximation the paper permits; it is not a provider guarantee.
    """
    quantified = 0.0
    unquantified = 0
    refs = []
    ordered_leases = sorted(leases, key=lambda lease: lease.get("allocation_id") or "")
    for lease in ordered_leases:
        cost = lease.get("estimated_cost")
        compatible = isinstance(cost, dict) and _unit_matches(cost.get("unit"), unit)
        if not compatible:
            unquantified += 1
            continue
        allocation_id = lease.get("allocation_id")
        reports = ((allocation_docs.get(allocation_id) or {}).get("consumption") or {}).get("reports") or []
        already_reflected = _reported_before(reports, unit, evidence_at)
        outstanding = max(0.0, float(cost.get("amount") or 0) - already_reflected)
        quantified += outstanding
        if outstanding and allocation_id:
            refs.append(allocation_id)
    return quantified, unquantified, refs


def _margin_for(policy: dict, unit: str) -> float:
    total = 0.0
    for margin in (policy or {}).get("safety_margins") or []:
        if _unit_matches(margin.get("unit"), unit):
            total += float(margin.get("amount") or 0)
    return total


def _class_rollout(entries: list[dict]) -> tuple[str, list[str]]:
    reasons = sorted({reason for entry in entries for reason in entry.get("reason_codes", [])})
    if any(entry["status"] == "unknown" for entry in entries):
        return "UNKNOWN", reasons
    failing = [entry for entry in entries if not entry.get("fits", True)]
    if not failing:
        return "AVAILABLE", reasons
    positive = any((entry.get("headroom") or 0) > 0 or (entry.get("observed_remaining") or 0) > 0 for entry in failing)
    if positive:
        return "CONSTRAINED", reasons
    future_reset = False
    for entry in failing:
        reset_at = entry.get("reset_at") or entry.get("available_at")
        if reset_at:
            try:
                if parse_time(reset_at, "reset_at") > parse_time(entry["evaluated_at"], "evaluated_at"):
                    future_reset = True
            except (ValueError, KeyError):
                pass
    return ("WAIT_CAPACITY" if future_reset else "CONSTRAINED"), reasons


def _eval_metered_class(
    rows,
    leases,
    allocation_docs,
    now,
    *,
    demand: dict | None,
    class_name: str,
    signal_types: set[str],
    policy: dict,
    resource: dict,
    mode: str,
    failure_watermarks: dict,
    conflicted_keys: set,
):
    if demand is None:
        return [], [], "AVAILABLE"
    entries = []
    refs = []
    matching = []
    for row in rows:
        observation = row.observation
        signal = row.signal
        if signal.get("type") not in signal_types:
            continue
        if signal.get("type") == "credit_balance":
            unit = signal.get("unit")
        else:
            reading = capacity_reading(observation)
            unit = reading.get("unit") if reading else signal.get("unit")
        if _unit_matches(unit, demand["unit"]):
            matching.append(row)
    if not matching:
        entries.append(
            {
                "class": class_name,
                "status": "unknown",
                "fits": False,
                "reason_codes": ["capacity_evidence_missing"],
                "demand": demand,
                "resource": resource,
                "evaluated_at": format_time(now),
            }
        )
        return entries, refs, "UNKNOWN"

    for row in sorted(matching, key=lambda item: (str(item.cap_key), item.observation["observation_id"])):
        observation = row.observation
        signal = row.signal
        facts = signal.get("facts") or {}
        evidence_at = row.observed_at
        is_fresh = _fresh(observation, now)
        constraint = {
            "class": class_name,
            "window_label": facts.get("group") or facts.get("limit_kind") or facts.get("model") or facts.get("label"),
            "window": signal.get("window"),
            "unit": demand["unit"],
            "demand": demand,
            "resource": resource,
            "observed_at": observation["observed_at"],
            "stale_after": observation["stale_after"],
            "evaluated_at": format_time(now),
            "fresh": is_fresh,
            "reason_codes": [],
        }
        if observation.get("observation_id"):
            constraint["evidence_ref"] = observation["observation_id"]
            refs.append(
                {
                    "kind": "observation",
                    "observation_id": observation["observation_id"],
                    "signal_type": signal.get("type"),
                    "class": class_name,
                }
            )
        if not is_fresh:
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("capacity_evidence_stale")
            entries.append(constraint)
            continue
        if _evidence_degraded(observation, failure_watermarks):
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("collector_evidence_degraded")
            entries.append(constraint)
            continue
        if row.cap_key in conflicted_keys:
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("conflicting_capacity_evidence")
            entries.append(constraint)
            continue
        if not _strict_ok(observation, mode):
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("strict_evidence_ineligible")
            entries.append(constraint)
            continue
        if signal.get("type") == "credit_balance":
            remaining = _number(facts.get("remaining"))
            reset_at = None
        else:
            reading = capacity_reading(observation) or {}
            used, limit = _number(reading.get("used")), _number(reading.get("limit"))
            remaining = limit - used if used is not None and limit is not None else None
            reset_at = reading.get("reset_at")
        if remaining is None:
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("capacity_reading_incomplete")
            entries.append(constraint)
            continue
        reserved, unquantified, allocation_refs = _reservation_effect(
            leases, allocation_docs, demand["unit"], evidence_at
        )
        margin = _margin_for(policy, demand["unit"])
        headroom = max(0.0, remaining - reserved - margin)
        fits = headroom >= float(demand["amount"])
        constraint.update(
            {
                "observed_remaining": remaining,
                "active_reservations": reserved,
                "unquantified_active_reservation_count": unquantified,
                "safety_margin": margin,
                "headroom": headroom,
                "reset_at": reset_at,
                "fits": fits,
                "status": "unknown" if unquantified else ("fits" if fits else "insufficient"),
            }
        )
        if allocation_refs:
            constraint["allocation_refs"] = sorted(allocation_refs)
            refs.extend({"kind": "allocation", "allocation_id": item, "class": class_name} for item in allocation_refs)
        if unquantified:
            constraint["fits"] = False
            constraint["reason_codes"].append("active_unquantified_lease_reservation")
        elif not fits:
            constraint["reason_codes"].append("insufficient_headroom")
        entries.append(constraint)
    outcome, _reasons = _class_rollout(entries)
    return entries, refs, outcome


def _eval_rate(
    observations, leases, allocation_docs, policy, demand, now, resource, mode, failure_watermarks, conflicted_keys
):
    if demand is None:
        return [], [], "AVAILABLE"
    matching = [
        item
        for item in _latest_by_key(observations, rate_limit_signal_key, "rate_limit")
        if _unit_matches((item.get("signal") or {}).get("unit"), demand["unit"])
    ]
    if not matching:
        return (
            [
                {
                    "class": "rate",
                    "status": "unknown",
                    "fits": False,
                    "reason_codes": ["rate_evidence_missing"],
                    "demand": demand,
                    "resource": resource,
                    "evaluated_at": format_time(now),
                }
            ],
            [],
            "UNKNOWN",
        )
    entries = []
    refs = []
    for observation in matching:
        signal = observation["signal"]
        facts = signal.get("facts") or {}
        fresh = _fresh(observation, now)
        constraint = {
            "class": "rate",
            "window": signal.get("window"),
            "window_label": (signal.get("window") or {}).get("duration"),
            "unit": demand["unit"],
            "demand": demand,
            "resource": resource,
            "observed_at": observation["observed_at"],
            "stale_after": observation["stale_after"],
            "evaluated_at": format_time(now),
            "fresh": fresh,
            "reason_codes": [],
        }
        if observation.get("observation_id"):
            constraint["evidence_ref"] = observation["observation_id"]
            refs.append(
                {
                    "kind": "observation",
                    "observation_id": observation["observation_id"],
                    "signal_type": "rate_limit",
                    "class": "rate",
                }
            )
        if not fresh:
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("rate_evidence_stale")
        elif _evidence_degraded(observation, failure_watermarks):
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("collector_evidence_degraded")
        elif rate_limit_signal_key(signal) in conflicted_keys:
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("conflicting_capacity_evidence")
        elif not _strict_ok(observation, mode):
            constraint.update(status="unknown", fits=False)
            constraint["reason_codes"].append("strict_evidence_ineligible")
        else:
            remaining = rate_limit_remaining(facts)
            if remaining is None:
                constraint.update(status="unknown", fits=False)
                constraint["reason_codes"].append("capacity_reading_incomplete")
            else:
                reserved, unquantified, allocation_refs = _reservation_effect(
                    leases, allocation_docs, demand["unit"], parse_time(observation["observed_at"], "observed_at")
                )
                margin = _margin_for(policy, demand["unit"])
                headroom = max(0.0, float(remaining) - reserved - margin)
                fits = headroom >= float(demand["amount"])
                constraint.update(
                    observed_remaining=remaining,
                    active_reservations=reserved,
                    unquantified_active_reservation_count=unquantified,
                    safety_margin=margin,
                    headroom=headroom,
                    reset_at=facts.get("reset_at"),
                    fits=fits,
                    status="unknown" if unquantified else ("fits" if fits else "insufficient"),
                )
                if allocation_refs:
                    constraint["allocation_refs"] = sorted(allocation_refs)
                    refs.extend(
                        {"kind": "allocation", "allocation_id": item, "class": "rate"} for item in allocation_refs
                    )
                if unquantified:
                    constraint["fits"] = False
                    constraint["reason_codes"].append("active_unquantified_lease_reservation")
                elif not fits:
                    constraint["reason_codes"].append("rate_headroom_insufficient")
        entries.append(constraint)
    outcome, _ = _class_rollout(entries)
    return entries, refs, outcome


def _eval_concurrency(observations, leases, seat_config, key, demand, now, resource, mode, failure_watermarks):
    sessions = int(demand["sessions"])
    max_concurrency = max_concurrency_for(seat_config)
    # `leases` is already scoped by the caller: either the canonical resource
    # pool or, for unknown scope, this exact legacy binding. Counting all of
    # those coordinated leases is deliberately conservative for shared pools.
    active_coordinated = len(leases)
    fallback = (
        lease_concurrency_observation(key, max_concurrency, active_coordinated, now)
        if max_concurrency is not None
        else None
    )
    sources = concurrency_signals(observations, now)
    if fallback is not None:
        sources.append(fallback)
    concurrency_key = lambda item: (  # noqa: E731 - local key projection is clearer than a nested def
        (item.get("signal") or {}).get("unit"),
        (((item.get("signal") or {}).get("window")) or {}).get("kind"),
        (item.get("provenance") or {}).get("source"),
    )
    conflicted = _conflicted_keys(sources, concurrency_key, {"concurrency"})
    constraint = {
        "class": "concurrency",
        "demand": {"sessions": sessions},
        "resource": resource,
        "evaluated_at": format_time(now),
        "reason_codes": [],
    }
    refs = []
    if fallback is not None:
        refs.append({"kind": "allocation-ledger", "source": "metewright-allocations", "class": "concurrency"})
    if not sources:
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("concurrency_evidence_missing")
        outcome, _ = _class_rollout([constraint])
        return [constraint], refs, outcome

    quantified = []
    incomplete = False
    for observation in sources:
        facts = (observation.get("signal") or {}).get("facts") or {}
        active, limit = _number(facts.get("active")), _number(facts.get("limit"))
        if active is None or limit is None:
            incomplete = True
            continue
        precedence = (observation.get("provenance") or {}).get("kind")
        quantified.append((limit - active, observation, active, limit, precedence))
    if not quantified:
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append(
            "capacity_reading_incomplete" if incomplete else "concurrency_evidence_missing"
        )
        outcome, _ = _class_rollout([constraint])
        return [constraint], refs, outcome

    headroom, selected, active, limit, _precedence = min(
        quantified, key=lambda item: (item[0], -PROVENANCE_PRECEDENCE.get(item[4], 0))
    )
    constraint.update(
        session_limit=limit,
        session_active=active,
        headroom=max(0, headroom),
    )
    if (selected.get("provenance") or {}).get("source") != "metewright-allocations":
        # Lease-ledger state is a current admission fact, not externally
        # observed evidence. Stamping it as evidence would make the decision
        # id depend on evaluation time and would overstate provider freshness.
        constraint.update(observed_at=selected["observed_at"], stale_after=selected["stale_after"], fresh=True)
    if selected.get("observation_id"):
        constraint["evidence_ref"] = selected["observation_id"]
        refs.append(
            {
                "kind": "observation",
                "observation_id": selected["observation_id"],
                "signal_type": "concurrency",
                "class": "concurrency",
            }
        )
    if concurrency_key(selected) in conflicted:
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("conflicting_capacity_evidence")
    elif _evidence_degraded(selected, failure_watermarks):
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("collector_evidence_degraded")
    elif not _strict_ok(selected, mode):
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("strict_evidence_ineligible")
    else:
        fits = float(max(0, headroom)) >= sessions
        constraint.update(status="fits" if fits else "insufficient", fits=fits)
        if not fits:
            constraint["reason_codes"].append("concurrency_headroom_insufficient")
            expiries = [lease.get("expires_at") for lease in leases if lease.get("expires_at")]
            if expiries:
                constraint["available_at"] = min(expiries)
    outcome, _ = _class_rollout([constraint])
    return [constraint], refs, outcome


def _eval_compute(observations, requirements, nodes, now, resource, mode, failure_watermarks):
    if not requirements:
        return [], [], "AVAILABLE"
    compute_rows = [item for item in observations if (item.get("signal") or {}).get("type") == "local_compute"]
    if nodes:
        compute_rows = [
            item for item in compute_rows if ((item.get("identity") or {}).get("observer") or {}).get("node") in nodes
        ]
    if not compute_rows:
        return (
            [
                {
                    "class": "local_compute",
                    "status": "unknown",
                    "fits": False,
                    "reason_codes": ["compute_signal_missing_or_stale"],
                    "demand": requirements,
                    "resource": resource,
                    "evaluated_at": format_time(now),
                }
            ],
            [],
            "UNKNOWN",
        )
    latest = max(compute_rows, key=evidence_sort_key)
    facts = (latest.get("signal") or {}).get("facts") or {}
    fresh = _fresh(latest, now)
    constraint = {
        "class": "local_compute",
        "demand": requirements,
        "resource": resource,
        "node": ((latest.get("identity") or {}).get("observer") or {}).get("node"),
        "observed_at": latest["observed_at"],
        "stale_after": latest["stale_after"],
        "evaluated_at": format_time(now),
        "fresh": fresh,
        "reason_codes": [],
    }
    refs = []
    if latest.get("observation_id"):
        constraint["evidence_ref"] = latest["observation_id"]
        refs.append(
            {
                "kind": "observation",
                "observation_id": latest["observation_id"],
                "signal_type": "local_compute",
                "class": "local_compute",
            }
        )
    if not fresh:
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("compute_signal_missing_or_stale")
    elif _evidence_degraded(latest, failure_watermarks):
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("collector_evidence_degraded")
    elif not _strict_ok(latest, mode):
        constraint.update(status="unknown", fits=False)
        constraint["reason_codes"].append("strict_evidence_ineligible")
    else:
        missing = []
        for requirement, fact in (("min_vram_bytes", "free_vram_bytes"), ("min_mem_bytes", "free_mem_bytes")):
            if requirement not in requirements:
                continue
            value = _number(facts.get(fact))
            if value is None:
                missing.append(fact + "_unknown")
            elif value < requirements[requirement]:
                missing.append(fact + "_below_requirement")
        constraint["facts"] = {
            "free_vram_bytes": facts.get("free_vram_bytes"),
            "free_mem_bytes": facts.get("free_mem_bytes"),
        }
        if missing:
            unknown = any(reason.endswith("_unknown") for reason in missing)
            constraint.update(status="unknown" if unknown else "insufficient", fits=False)
            constraint["reason_codes"].extend(missing)
        else:
            constraint.update(status="fits", fits=True)
    outcome, _ = _class_rollout([constraint])
    return [constraint], refs, outcome


def _resolution_resource(resolution: dict) -> dict:
    return {
        "resource_key": resolution.get("resource_key"),
        "entitlement_key": resolution.get("entitlement_key"),
        "tenant_id": resolution.get("tenant_id"),
        "entitlement_id": resolution.get("entitlement_id"),
        "pool_id": resolution.get("pool_id"),
        "scope": resolution.get("resource_scope") or "unknown",
        "resolution_status": resolution.get("status"),
    }


def _merge_reasons(*parts):
    seen = []
    for part in parts:
        for reason in part or []:
            if reason not in seen:
                seen.append(reason)
    return seen


def _candidate_result(
    seat_config,
    key,
    observations,
    pool_observations,
    resolution,
    leases,
    allocation_docs,
    bounds,
    demand_document,
    request,
    now,
):
    provider, account, seat = key
    identity = {"provider": provider, "account": account, "seat": seat}
    mode = request.get("mode", "strict")
    resource = _resolution_resource(resolution)
    reasons = []
    constraints = []
    evidence_refs = []
    requirements = demand_document.get("requirements") or {}
    capability_requirements = {
        field: requirements[field]
        for field in ("model_tier", "min_context_tokens", "features")
        if field in requirements
    }
    capability_requirements.update(bounds["local_compute"])

    if seat_config is None:
        return {
            "identity": identity,
            "outcome": "INELIGIBLE",
            "dispatch_allowed": False,
            "reason_codes": ["candidate_not_authorized"],
            "constraints": [],
            "evidence_refs": [],
            "resource": resource,
        }
    if seat_config.get("disabled"):
        return {
            "identity": identity,
            "outcome": "DISABLED",
            "dispatch_allowed": False,
            "reason_codes": ["seat_disabled"],
            "constraints": [],
            "evidence_refs": [],
            "resource": resource,
        }

    providers = set(((request.get("constraints") or {}).get("providers")) or [])
    capability_reasons = []
    if providers and provider not in providers:
        capability_reasons.append("provider_excluded_by_constraint")
    capability_reasons.extend(capability_exclusions(seat_capabilities(seat_config), capability_requirements))
    locality = requirements.get("locality") or {}
    allowed_nodes = set(locality.get("allowed_nodes") or [])
    attested_nodes = {
        ((item.get("identity") or {}).get("observer") or {}).get("node")
        for item in observations
        if ((item.get("identity") or {}).get("observer") or {}).get("node")
    }
    if allowed_nodes and not (allowed_nodes & attested_nodes):
        capability_reasons.append("topology_node_not_attested")
    max_cost = (requirements.get("policy") or {}).get("max_cost")
    if max_cost:
        for bound in (bounds["subscription"], bounds["budget"], bounds["rate"]):
            if (
                bound
                and bound.get("unit") == max_cost.get("unit")
                and bound.get("amount", 0) > max_cost.get("amount", 0)
            ):
                capability_reasons.append("policy_max_cost_exceeded")
    if capability_reasons:
        return {
            "identity": identity,
            "outcome": "INELIGIBLE",
            "dispatch_allowed": False,
            "reason_codes": sorted(set(capability_reasons)),
            "constraints": [],
            "evidence_refs": [],
            "resource": resource,
        }

    if resolution.get("status") != "resolved":
        constraints.append(
            {
                "class": "resource_identity",
                "status": "unknown",
                "fits": False,
                "reason_codes": ["resource_scope_unknown"],
                "detail": resolution.get("reason"),
                "resource": resource,
                "evaluated_at": format_time(now),
            }
        )
        reasons.append("resource_scope_unknown")
        outcome = "UNKNOWN"
    else:
        failure_watermarks = _adapter_failure_watermarks(pool_observations + observations)
        metered_conflicts = _conflicted_keys(
            pool_observations,
            lambda item: capacity_signal_key(item.get("signal") or {}),
            {"quota_usage", "cost_budget", "credit_balance"},
        )
        rate_conflicts = _conflicted_keys(
            pool_observations,
            lambda item: rate_limit_signal_key(item.get("signal") or {}),
            {"rate_limit"},
        )
        metered_rows = scan_observations(pool_observations).latest_by_key.values()
        subscription_constraints, refs, subscription_outcome = _eval_metered_class(
            metered_rows,
            leases,
            allocation_docs,
            now,
            demand=bounds["subscription"],
            class_name="subscription",
            signal_types={"quota_usage", "credit_balance"},
            policy=request.get("policy") or {},
            resource=resource,
            mode=mode,
            failure_watermarks=failure_watermarks,
            conflicted_keys=metered_conflicts,
        )
        budget_constraints, budget_refs, budget_outcome = _eval_metered_class(
            metered_rows,
            leases,
            allocation_docs,
            now,
            demand=bounds["budget"],
            class_name="budget",
            signal_types={"cost_budget"},
            policy=request.get("policy") or {},
            resource=resource,
            mode=mode,
            failure_watermarks=failure_watermarks,
            conflicted_keys=metered_conflicts,
        )
        rate_constraints, rate_refs, rate_outcome = _eval_rate(
            pool_observations,
            leases,
            allocation_docs,
            request.get("policy") or {},
            bounds["rate"],
            now,
            resource,
            mode,
            failure_watermarks,
            rate_conflicts,
        )
        concurrency_constraints, concurrency_refs, concurrency_outcome = _eval_concurrency(
            pool_observations,
            leases,
            seat_config,
            key,
            bounds["concurrency"],
            now,
            resource,
            mode,
            failure_watermarks,
        )
        compute_constraints, compute_refs, compute_outcome = _eval_compute(
            observations, bounds["local_compute"], allowed_nodes, now, resource, mode, failure_watermarks
        )
        constraints.extend(
            subscription_constraints
            + budget_constraints
            + rate_constraints
            + concurrency_constraints
            + compute_constraints
        )
        evidence_refs.extend(refs + budget_refs + rate_refs + concurrency_refs + compute_refs)
        outcomes = [subscription_outcome, budget_outcome, rate_outcome, concurrency_outcome, compute_outcome]
        if "UNKNOWN" in outcomes:
            outcome = "UNKNOWN"
        elif "CONSTRAINED" in outcomes:
            outcome = "CONSTRAINED"
        elif "WAIT_CAPACITY" in outcomes:
            outcome = "WAIT_CAPACITY"
        else:
            outcome = "AVAILABLE"
    for constraint in constraints:
        reasons = _merge_reasons(reasons, constraint.get("reason_codes"))
    if outcome == "UNKNOWN" and ((requirements.get("policy") or {}).get("exclude_unknown")):
        outcome = "INELIGIBLE"
        reasons.append("state_unknown_excluded_by_policy")
    dispatch_allowed = outcome == "AVAILABLE"
    return {
        "identity": identity,
        "outcome": outcome,
        "dispatch_allowed": dispatch_allowed,
        "reason_codes": sorted(set(reasons)) or ["all_constraints_satisfied"],
        "constraints": constraints,
        "evidence_refs": evidence_refs,
        "resource": resource,
        "freshness": _candidate_freshness(constraints),
    }


def _candidate_freshness(constraints):
    stamped = [item for item in constraints if item.get("observed_at")]
    if not stamped:
        return {"fresh": False, "evidence_count": 0, "observed_at": None, "stale_after": None}
    return {
        "fresh": all(item.get("fresh", True) for item in stamped),
        "evidence_count": len(stamped),
        "observed_at": max(item["observed_at"] for item in stamped),
        "stale_after": min(item["stale_after"] for item in stamped if item.get("stale_after")),
    }


def _sort_candidates(candidates):
    def key(item):
        headrooms = [
            c.get("headroom") for c in item.get("constraints", []) if isinstance(c.get("headroom"), (int, float))
        ]
        return (
            _OUTCOME_ORDER[item["outcome"]],
            -(max(headrooms) if headrooms else -1),
            item["identity"]["provider"],
            "" if item["identity"].get("account") is None else item["identity"]["account"],
            item["identity"]["seat"],
        )

    ordered = sorted(candidates, key=key)
    rank = 1
    for item in ordered:
        if item["outcome"] == "AVAILABLE":
            item["rank"] = rank
            rank += 1
    return ordered


def _stable_decision_part(value):
    """Decision-id input with evaluation timestamps removed, facts retained."""
    if isinstance(value, dict):
        return {
            key: _stable_decision_part(child)
            for key, child in value.items()
            if key not in {"generated_at", "evaluated_at"}
        }
    if isinstance(value, list):
        return [_stable_decision_part(child) for child in value]
    return value


def _decision_id(demand, mode, candidates):
    basis = {
        "demand_id": demand.get("demand_id"),
        "idempotency_key": demand.get("idempotency_key"),
        "requirements": demand.get("requirements"),
        "mode": mode,
        "policy_version": PREFLIGHT_POLICY_VERSION,
        "candidates": _stable_decision_part(candidates),
    }
    encoded = json.dumps(basis, sort_keys=True, separators=(",", ":"))
    return "preflight-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def preflight_document(store, config: dict, request: dict, now: datetime) -> dict:
    demand = request["demand"]
    bounds, _ = demand_bounds(demand)
    mode = request.get("mode", "strict")
    entitlements = store.portfolio_entitlements()
    seat_configs = seat_config_map(store, config)
    observed_keys = set(store.seat_observations())
    if request.get("candidates") is not None:
        keys = [(item["provider"], item.get("account"), item["seat"]) for item in request["candidates"]]
    else:
        keys = sorted(seat_configs, key=lambda item: (item[0], "" if item[1] is None else item[1], item[2]))
    evidence_keys = sorted(
        set(seat_configs) | observed_keys | set(keys),
        key=lambda item: (item[0], "" if item[1] is None else item[1], item[2]),
    )
    observations_by_key = {key: store.observations_for_identity(*key) for key in evidence_keys}
    all_observations = [item for key in evidence_keys for item in observations_by_key[key]]
    grouped = group_observations_by_resource(all_observations, entitlements)
    groups_by_resource = {}
    groups_by_raw_key = {}
    for entry in grouped:
        resolutions = entry["resolutions"]
        resolved = [item for item in resolutions if item.get("status") == "resolved"]
        if resolved and len({item["resource_key"] for item in resolved}) == 1:
            groups_by_resource[resolved[0]["resource_key"]] = entry
        raw_keys = set()
        for observation in entry["observations"]:
            identity = observation.get("identity") or {}
            raw_keys.add((identity.get("provider"), identity.get("account"), identity.get("seat")))
        for raw in raw_keys:
            groups_by_raw_key.setdefault(raw, []).append(entry)

    active_leases = store.active_leases(now)
    allocation_docs = _allocation_docs_by_id(store, active_leases, now)
    lease_entries = {}
    for lease in active_leases:
        identity = lease["identity"]
        key = (identity["provider"], identity.get("account"), identity["seat"])
        resolution = resolve_seat_key(*key, entitlements)
        lease_entries.setdefault(
            resolution.get("resource_key") if resolution.get("status") == "resolved" else ("raw", key), []
        ).append(lease)

    candidates = []
    for key in keys:
        observations = observations_by_key.get(key, store.observations_for_identity(*key))
        entries = groups_by_raw_key.get(key, [])
        if entries:
            # A raw binding must resolve to one canonical pool. Multiple groups
            # or a non-resolved group is unknown-scope evidence, not affirmative capacity.
            resolutions = [resolution for entry in entries for resolution in entry["resolutions"]]
            resolution = summarize_resolutions(resolutions)
            if (
                len(entries) != 1
                or len({item.get("resource_key") for item in resolutions if item.get("resource_key")}) > 1
            ):
                resolution = dict(resolution)
                resolution["status"] = "ambiguous"
                resolution["resource_key"] = None
                resolution["entitlement_key"] = None
                resolution["reason"] = "legacy seat observations resolve to multiple canonical groups"
        else:
            resolution = resolve_seat_key(*key, entitlements)
        pool_observations = []
        leases = []
        if resolution.get("status") == "resolved":
            entry = groups_by_resource.get(resolution.get("resource_key"))
            pool_observations = list((entry or {}).get("observations") or observations)
            leases = lease_entries.get(resolution.get("resource_key"), [])
        else:
            pool_observations = observations
            leases = lease_entries.get(("raw", key), [])
        candidates.append(
            _candidate_result(
                seat_configs.get(key),
                key,
                observations,
                pool_observations,
                resolution,
                leases,
                allocation_docs,
                bounds,
                demand,
                request,
                now,
            )
        )
    ordered = _sort_candidates(candidates)
    if not ordered:
        outcome = "UNKNOWN"
    elif any(item["outcome"] == "AVAILABLE" for item in ordered):
        outcome = "AVAILABLE"
    elif any(item["outcome"] == "CONSTRAINED" for item in ordered):
        outcome = "CONSTRAINED"
    elif any(item["outcome"] == "WAIT_CAPACITY" for item in ordered):
        outcome = "WAIT_CAPACITY"
    elif any(item["outcome"] == "UNKNOWN" for item in ordered):
        outcome = "UNKNOWN"
    elif any(item["outcome"] == "INELIGIBLE" for item in ordered):
        outcome = "INELIGIBLE"
    else:
        outcome = "DISABLED"
    return {
        "schema_version": PREFLIGHT_SCHEMA_VERSION,
        "generated_at": format_time(now),
        "decision_id": _decision_id(demand, mode, ordered),
        "policy_version": PREFLIGHT_POLICY_VERSION,
        "mode": mode,
        "advisory": mode == "advisory",
        "outcome": outcome,
        "demand": {
            "demand_id": demand.get("demand_id"),
            "idempotency_key": demand.get("idempotency_key"),
            "consumer": demand.get("consumer"),
            "join_keys": demand.get("join_keys") or {},
        },
        "candidates": ordered,
        "summary": {
            "candidate_count": len(ordered),
            "available_count": sum(1 for item in ordered if item["outcome"] == "AVAILABLE"),
            "unknown_count": sum(1 for item in ordered if item["outcome"] == "UNKNOWN"),
            "disabled_count": sum(1 for item in ordered if item["outcome"] == "DISABLED"),
            "ineligible_count": sum(1 for item in ordered if item["outcome"] == "INELIGIBLE"),
        },
    }
