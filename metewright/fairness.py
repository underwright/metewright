"""Fair-share and pacing advice for pooled seats (gh-161).

Everything here is advisory inference over two kinds of evidence:

- consumer-attributed allocation leases and their consumption reports
  (``POST /v1/pick`` with ``consumer``, ``POST /v1/allocations/{id}/consumption``);
- the latest fresh ``quota_usage`` observation for the seat.

The feature is opt-in. A seat only takes part in fair-share ranking when its
config entry carries a ``fair_share`` block and the pick request names a
``consumer``; every other seat ranks exactly as before. Orchestrators enforce;
Metewright only reports.

Config shape (``seats[].fair_share``)::

    {"shares": {"team-a": 0.6, "team-b": 0.4}}      # explicit fractions, sum <= 1
    {"weights": {"team-a": 3, "team-b": 1}}          # normalized to fractions
    optional: "default_share": 0.1                   # share for unlisted consumers
    optional: "window_seconds": 18000                # accounting window override
"""

import math
import re
from datetime import timedelta

from metewright.derive import format_time, parse_time

MODEL = "fair-share-v1"
PACING_MODEL = "sustainable-rate-v1"
CONSUMER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}$")
FAIR_SHARE_KEYS = {"shares", "weights", "default_share", "window_seconds"}
SHARE_EPSILON = 1e-9
# ISO-8601 durations as emitted by probes (PT5H, P7D, P1M). Months/years are
# approximated (30d / 365d); the approximation is reported as the window basis.
_DURATION = re.compile(
    r"^P(?:(?P<years>\d+(?:\.\d+)?)Y)?(?:(?P<months>\d+(?:\.\d+)?)M)?(?:(?P<weeks>\d+(?:\.\d+)?)W)?"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)
_DURATION_SECONDS = {
    "years": 365 * 86400,
    "months": 30 * 86400,
    "weeks": 7 * 86400,
    "days": 86400,
    "hours": 3600,
    "minutes": 60,
    "seconds": 1,
}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_consumer(value, path: str) -> list:
    if not isinstance(value, str) or not CONSUMER_PATTERN.fullmatch(value):
        return [f"{path} must be 1-128 chars of [A-Za-z0-9._:@/+-] starting with an alphanumeric"]
    return []


def validate_fair_share(block, path: str) -> list:
    """Validate an optional seats[].fair_share block; returns error strings."""
    if block is None:
        return []
    if not isinstance(block, dict):
        return [f"{path} must be an object"]
    errors = []
    unknown = sorted(set(block) - FAIR_SHARE_KEYS)
    if unknown:
        errors.append(f"unknown {path} field(s): " + ",".join(unknown))
    has_shares = "shares" in block
    has_weights = "weights" in block
    if has_shares == has_weights:
        errors.append(f"{path} must declare exactly one of shares or weights")
    for field in ("shares", "weights"):
        if field not in block:
            continue
        mapping = block[field]
        if not isinstance(mapping, dict) or not mapping:
            errors.append(f"{path}.{field} must be a non-empty object of consumer -> number")
            continue
        for consumer, value in mapping.items():
            errors.extend(validate_consumer(consumer, f"{path}.{field} key"))
            if not _is_number(value) or value <= 0 or (field == "shares" and value > 1):
                bound = "in (0, 1]" if field == "shares" else "positive"
                errors.append(f"{path}.{field}.{consumer} must be a number {bound}")
        if field == "shares" and all(_is_number(v) for v in mapping.values()):
            if sum(mapping.values()) > 1 + SHARE_EPSILON:
                errors.append(f"{path}.shares must sum to at most 1")
    if "default_share" in block:
        value = block["default_share"]
        if not _is_number(value) or value <= 0 or value > 1:
            errors.append(f"{path}.default_share must be a number in (0, 1]")
    if "window_seconds" in block:
        value = block["window_seconds"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 60 or value > 400 * 86400:
            errors.append(f"{path}.window_seconds must be an integer from 60 through 34560000")
    return errors


def configured_shares(block) -> dict:
    """consumer -> share fraction (weights are normalized to sum to 1)."""
    if not isinstance(block, dict):
        return {}
    if isinstance(block.get("shares"), dict):
        return {consumer: float(value) for consumer, value in block["shares"].items()}
    weights = block.get("weights")
    if isinstance(weights, dict) and weights:
        total = float(sum(weights.values()))
        return {consumer: float(value) / total for consumer, value in weights.items()}
    return {}


def share_for(block, consumer: str):
    """(share, source) for a consumer; (None, None) when the consumer is not governed."""
    shares = configured_shares(block)
    if consumer in shares:
        return shares[consumer], "config.shares" if "shares" in block else "config.weights"
    if isinstance(block, dict) and _is_number(block.get("default_share")):
        return float(block["default_share"]), "config.default_share"
    return None, None


def parse_window_duration(value):
    if not isinstance(value, str):
        return None
    match = _DURATION.fullmatch(value)
    if not match or not any(match.groupdict().values()):
        return None
    return sum(float(number) * _DURATION_SECONDS[name] for name, number in match.groupdict().items() if number)


def accounting_window(block, quota_observation, now):
    """(window_start | None, basis). None means all attributed history counts."""
    if isinstance(block, dict) and isinstance(block.get("window_seconds"), int):
        return now - timedelta(seconds=block["window_seconds"]), "config.window_seconds"
    if quota_observation is not None:
        signal = quota_observation["signal"]
        reset_at = (signal.get("facts") or {}).get("reset_at")
        duration = parse_window_duration((signal.get("window") or {}).get("duration"))
        if reset_at is not None and duration:
            start = parse_time(reset_at, "facts.reset_at") - timedelta(seconds=duration)
            if start <= now:
                return start, "quota_window"
    return None, "all_attributed_history"


def _reported_at(report):
    try:
        return parse_time(report["reported_at"], "reported_at")
    except (KeyError, ValueError):
        return None


def consumer_usage(allocations: list[dict], since, now) -> dict:
    """consumer key -> unit -> {consumed, reserved}; unattributed leases key as None.

    consumed: consumption reports in the window. reserved: estimated cost of
    still-active leases that have not reported consumption yet (so a lease is
    never counted twice).
    """
    usage = {}
    for allocation in allocations:
        lease = allocation["lease"]
        consumer = lease.get("consumer")
        reports = allocation["consumption"]["reports"]
        for report in reports:
            at = _reported_at(report)
            if since is not None and (at is None or at < since):
                continue
            bucket = usage.setdefault(consumer, {}).setdefault(report["unit"], {"consumed": 0.0, "reserved": 0.0})
            bucket["consumed"] += float(report["amount"])
        if lease.get("status") == "active" and not reports and lease.get("estimated_cost"):
            cost = lease["estimated_cost"]
            bucket = usage.setdefault(consumer, {}).setdefault(cost["unit"], {"consumed": 0.0, "reserved": 0.0})
            bucket["reserved"] += float(cost["amount"])
    return usage


def _quota_unit_limit(quota_observation):
    if quota_observation is None:
        return None, None
    signal = quota_observation["signal"]
    unit = signal.get("unit")
    limit = (signal.get("facts") or {}).get("limit")
    if limit is None and unit == "percent":
        limit = 100.0
    return unit, (float(limit) if _is_number(limit) and limit > 0 else None)


def _comparison_unit(usage: dict, quota_unit, request_unit):
    units = {unit for per_unit in usage.values() for unit in per_unit}
    for preferred in (quota_unit, request_unit):
        if preferred is not None and preferred in units:
            return preferred
    if len(units) == 1:
        return next(iter(units))
    return None


def assess_consumer(block, consumer, allocations, quota_observation, now, request_unit=None) -> dict:
    """Has `consumer` used its configured share of this seat's current window?"""
    share, source = share_for(block, consumer)
    since, window_basis = accounting_window(block, quota_observation, now)
    document = {
        "type": "inference",
        "advisory": True,
        "model": MODEL,
        "consumer": consumer,
        "share": round(share, 6) if share is not None else None,
        "share_source": source,
        "window_start": format_time(since) if since is not None else None,
        "window_basis": window_basis,
        "unit": None,
        "consumed": None,
        "reserved": None,
        "allowance": None,
        "attributed_total": None,
        "basis": None,
        "status": "unknown",
    }
    if share is None:
        document["status"] = "unconfigured_consumer"
        return document
    usage = consumer_usage(allocations, since, now)
    quota_unit, limit = _quota_unit_limit(quota_observation)
    unit = _comparison_unit(usage, quota_unit, request_unit)
    if unit is None:
        if not usage:
            document.update(consumed=0.0, reserved=0.0, basis="no_attributed_consumption", status="within_share")
        return document
    mine = usage.get(consumer, {}).get(unit, {"consumed": 0.0, "reserved": 0.0})
    spent = mine["consumed"] + mine["reserved"]
    total = sum(
        per_unit.get(unit, {}).get("consumed", 0.0) + per_unit.get(unit, {}).get("reserved", 0.0)
        for per_unit in usage.values()
    )
    document.update(
        unit=unit,
        consumed=round(mine["consumed"], 6),
        reserved=round(mine["reserved"], 6),
        attributed_total=round(total, 6),
    )
    if limit is not None and unit == quota_unit:
        allowance = share * limit
        document.update(allowance=round(allowance, 6), basis="quota_limit")
        document["status"] = "share_consumed" if spent >= allowance - SHARE_EPSILON else "within_share"
    elif total > 0:
        document["basis"] = "attributed_proportion"
        document["status"] = "share_consumed" if spent / total > share + SHARE_EPSILON else "within_share"
    else:
        document.update(basis="no_attributed_consumption", status="within_share")
    return document


def consumer_breakdown(block, allocations, quota_observation, now):
    """Per-consumer consumption for a shared seat (status/seat detail); None when no data or config."""
    attributed = any(allocation["lease"].get("consumer") for allocation in allocations)
    if block is None and not attributed:
        return None
    since, window_basis = accounting_window(block, quota_observation, now)
    usage = consumer_usage(allocations, since, now)
    shares = configured_shares(block)
    names = sorted(set(shares) | {name for name in usage if name is not None})
    consumers = []
    for name in names:
        share, source = share_for(block, name) if block is not None else (None, None)
        leases = [a["lease"] for a in allocations if a["lease"].get("consumer") == name]
        consumers.append(
            {
                "consumer": name,
                "share": round(share, 6) if share is not None else None,
                "share_source": source,
                "active_lease_count": sum(1 for lease in leases if lease.get("status") == "active"),
                "lease_count": len(leases),
                "usage": _usage_rows(usage.get(name, {})),
            }
        )
    unattributed = usage.get(None)
    return {
        "type": "fact",
        "fair_share_configured": block is not None,
        "window_start": format_time(since) if since is not None else None,
        "window_basis": window_basis,
        "consumers": consumers,
        "unattributed": _usage_rows(unattributed) if unattributed else [],
    }


def _usage_rows(per_unit: dict) -> list:
    return [
        {"unit": unit, "consumed": round(values["consumed"], 6), "reserved": round(values["reserved"], 6)}
        for unit, values in sorted(per_unit.items())
    ]


def pacing_document(quota_observation, now, burn_rate_per_hour=None, block=None, allocations=None) -> dict:
    """Sustainable consumption rate for the seat's current window (remaining / time-to-reset).

    Cold start (no fresh quota evidence, unknown limit or reset) stays
    ``status: unknown`` — no rate is fabricated.
    """
    document = {
        "type": "inference",
        "advisory": True,
        "model": PACING_MODEL,
        "status": "unknown",
        "unit": None,
        "remaining": None,
        "reset_at": None,
        "seconds_to_reset": None,
        "sustainable_rate_per_hour": None,
        "burn_rate_per_hour": burn_rate_per_hour,
        "pace": "unknown",
        "reason": None,
    }
    if quota_observation is None:
        document["reason"] = "no fresh quota usage evidence"
        return document
    signal = quota_observation["signal"]
    facts = signal.get("facts") or {}
    unit, limit = _quota_unit_limit(quota_observation)
    used = facts.get("used")
    reset_at = facts.get("reset_at")
    document.update(unit=unit, reset_at=reset_at)
    if not _is_number(used) or limit is None:
        document["reason"] = "quota used/limit unknown"
        return document
    if reset_at is None:
        document["reason"] = "window reset time unknown"
        return document
    seconds = (parse_time(reset_at, "facts.reset_at") - now).total_seconds()
    if seconds <= 0:
        document["reason"] = "window reset time has passed; awaiting fresh evidence"
        return document
    remaining = max(0.0, limit - float(used))
    rate = remaining / (seconds / 3600.0)
    document.update(
        status="ok",
        remaining=round(remaining, 6),
        seconds_to_reset=int(seconds),
        sustainable_rate_per_hour=round(rate, 6),
    )
    if burn_rate_per_hour is not None:
        document["pace"] = "over_pace" if burn_rate_per_hour > rate + SHARE_EPSILON else "within_pace"
    if block is not None:
        since, _ = accounting_window(block, quota_observation, now)
        usage = consumer_usage(allocations or [], since, now)
        per_consumer = []
        for name, share in sorted(configured_shares(block).items()):
            spent = usage.get(name, {}).get(unit)
            consumed = (spent["consumed"] + spent["reserved"]) if spent else 0.0
            left = max(0.0, share * limit - consumed)
            # The pooled remaining caps every consumer's personal allowance.
            left = min(left, remaining)
            per_consumer.append(
                {
                    "consumer": name,
                    "share": round(share, 6),
                    "remaining_allowance": round(left, 6),
                    "sustainable_rate_per_hour": round(left / (seconds / 3600.0), 6),
                }
            )
        document["consumers"] = per_consumer
    return document
