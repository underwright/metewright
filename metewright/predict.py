from datetime import datetime, timedelta, timezone
from statistics import pstdev

MODEL = "deterministic-burn-rate/v1"
WINDOW = timedelta(hours=6)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def format_time(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def quota_key(observation):
    signal = observation["signal"]
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    return (
        signal.get("unit"),
        window.get("kind"),
        window.get("duration"),
        facts.get("limit_kind"),
        facts.get("model"),
    )


def metered_view(observation):
    """Return `observation` with metered facts normalized to used/limit/reset_at.

    quota_usage passes through untouched. cost_budget (gh-155) is projected
    onto the same shape — spent→used, cap→limit, period_end→reset_at — so the
    burn-rate/time-to-cap math is identical to quota. Returns None for other
    signal types.
    """
    from metewright.derive import capacity_reading

    signal = observation["signal"]
    if signal["type"] == "quota_usage":
        return observation
    if signal["type"] != "cost_budget":
        return None
    reading = capacity_reading(observation)
    facts = {
        **(signal.get("facts") or {}),
        "used": reading["used"],
        "limit": reading["limit"],
        "reset_at": reading["reset_at"],
    }
    return {**observation, "signal": {**signal, "unit": reading["unit"], "facts": facts}}


def grouped_quota(observations):
    groups = {}
    for observation in observations:
        observation = metered_view(observation)
        if observation is None:
            continue
        facts = observation["signal"].get("facts", {})
        if isinstance(facts.get("used"), (int, float)) and isinstance(facts.get("limit"), (int, float)):
            groups.setdefault((observation["signal"]["type"], *quota_key(observation)), []).append(observation)
    for group in groups.values():
        group.sort(key=lambda item: parse_time(item["observed_at"]))
    return groups


def choose_series(groups):
    candidates = []
    for group in groups.values():
        latest = group[-1]
        facts = latest["signal"]["facts"]
        ratio = facts["used"] / facts["limit"] if facts["limit"] > 0 else 0
        candidates.append((parse_time(latest["observed_at"]), ratio, group))
    if not candidates:
        return []
    return sorted(candidates, key=lambda item: (item[0], item[1]))[-1][2]


def positive_rates(series, now, window=WINDOW):
    points = [item for item in series if now - window <= parse_time(item["observed_at"]) <= now + timedelta(minutes=5)]
    rates = []
    for previous, current in zip(points, points[1:]):
        elapsed = (parse_time(current["observed_at"]) - parse_time(previous["observed_at"])).total_seconds()
        consumed = current["signal"]["facts"]["used"] - previous["signal"]["facts"]["used"]
        if elapsed > 0 and consumed > 0:
            rates.append((consumed / elapsed, elapsed))
    return points, rates


def weighted_average(rates):
    total_weight = sum(weight for _rate, weight in rates)
    return sum(rate * weight for rate, weight in rates) / total_weight if total_weight else None


def coefficient_of_variance(rates):
    if len(rates) < 2:
        return 0.0
    values = [rate for rate, _weight in rates]
    mean = sum(values) / len(values)
    return pstdev(values) / mean if mean > 0 else 0.0


def learn_reset_cadence(observations):
    reset_times = sorted(
        {
            parse_time(item["signal"]["facts"]["reset_at"])
            for item in observations
            if item["signal"]["type"] == "quota_usage" and item["signal"].get("facts", {}).get("reset_at")
        }
    )
    intervals = [(current - previous).total_seconds() for previous, current in zip(reset_times, reset_times[1:])]
    intervals = [interval for interval in intervals if interval > 0]
    if len(intervals) < 2:
        return None
    mean = sum(intervals) / len(intervals)
    variance = pstdev(intervals) / mean if mean else 1.0
    return {"seconds": mean, "confidence": "high" if variance <= 0.1 else "medium" if variance <= 0.3 else "low"}


def _format_window(window):
    seconds = window.total_seconds()
    if seconds < 3600:
        return f"{seconds / 60:g}m"
    return f"{seconds / 3600:g}h"


def analyze_burn_rate(observations, now, window=None):
    window = window or WINDOW
    series = choose_series(grouped_quota(observations))
    result = {
        "prediction": None,
        "confidence": "low",
        "assumptions": [],
        "latest_quota": series[-1] if series else None,
        "burn_rate_per_second": None,
        "reset_cadence": learn_reset_cadence(observations),
        "window_seconds": int(window.total_seconds()),
    }
    if not series:
        result["assumptions"].append("no quota usage evidence")
        return result
    latest = series[-1]
    if now > parse_time(latest["stale_after"]):
        result["assumptions"].append("latest quota evidence is stale")
        return result
    points, rates = positive_rates(series, now, window)
    if len(points) < 3 or len(rates) < 2:
        result["assumptions"].append("insufficient burn-rate observations for exhaustion projection")
        return result
    span = (parse_time(points[-1]["observed_at"]) - parse_time(points[0]["observed_at"])).total_seconds()
    if span < 1800:
        result["assumptions"].append("burn-rate history spans too little time for a stable projection")
        return result
    rate = weighted_average(rates)
    variance = coefficient_of_variance(rates)
    result["burn_rate_per_second"] = rate
    facts = latest["signal"]["facts"]
    remaining = facts["limit"] - facts["used"]
    if not rate or remaining <= 0:
        result["assumptions"].append("no positive remaining capacity and burn-rate pair")
        return result
    projected = now + timedelta(seconds=remaining / rate)
    reset_at = facts.get("reset_at")
    if reset_at and projected > parse_time(reset_at):
        result["confidence"] = "medium"
        result["assumptions"].append("current burn rate reaches the window reset before exhaustion")
        return result
    density_per_hour = len(points) / max(span / 3600, 0.5)
    if density_per_hour >= 1 and variance <= 0.2:
        confidence = "high"
    elif density_per_hour >= 0.5 and variance <= 0.5:
        confidence = "medium"
    else:
        confidence = "low"
    result["confidence"] = confidence
    result["assumptions"].append(f"current {_format_window(window)} moving-average burn rate remains constant")
    if result["reset_cadence"]:
        result["assumptions"].append(f"learned reset cadence is {round(result['reset_cadence']['seconds'])} seconds")
    result["prediction"] = {
        "exhausted_at": format_time(projected),
        "confidence": confidence,
        "basis": "inferred",
        "model": MODEL,
        "generated_at": format_time(now),
        "valid_until": latest["stale_after"],
    }
    return result
