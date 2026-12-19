"""Burn-rate + time-to-exhaustion forecasting over journaled quota_usage series.

Linear projection only (gh-63): least-squares slope over the current quota
window's observations, projected exhaustion at used=100% (or used=limit for
non-percent units). cost_budget series (gh-155) are projected the same way:
spent/cap is the utilization, so exhaustion is time-to-cap. Reset boundaries are detected via facts.reset_at when
present, or a >30pt usage drop between consecutive points.
"""

import logging
from datetime import datetime, timezone

from metewright.predict import metered_view
from metewright.probes import base_observation

log = logging.getLogger(__name__)

RESET_DROP_THRESHOLD_PCT = 30.0
MIN_RATE_PCT_PER_DAY = 0.01


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _used_pct(observation: dict) -> float | None:
    """Normalize a metered observation to a 0-100+ utilization percent."""
    observation = metered_view(observation) if observation.get("signal", {}).get("type") else None
    if observation is None:
        return None
    signal = observation.get("signal") or {}
    facts = signal.get("facts") or {}
    used = facts.get("used")
    if not isinstance(used, (int, float)):
        return None
    if signal.get("unit") == "percent":
        return float(used)
    limit = facts.get("limit")
    if isinstance(limit, (int, float)) and limit > 0:
        return float(used) / limit * 100.0
    return None


def _window_key(observation: dict) -> tuple:
    signal = (metered_view(observation) or observation).get("signal") or {}
    window = signal.get("window") or {}
    return (signal.get("unit"), window.get("kind"), window.get("duration"))


def _current_window_rows(rows: list[tuple[datetime, float, str | None]]) -> list[tuple[datetime, float, str | None]]:
    """Keep only rows from the latest quota window.

    Rows carry (observed_at, used_pct, reset_at). Prefer facts.reset_at grouping;
    fall back to cutting at the last >threshold usage drop (window reset).
    """
    if not rows:
        return rows
    latest_reset = rows[-1][2]
    if latest_reset:
        current = [r for r in rows if r[2] == latest_reset]
        if len(current) >= 2:
            return current
    cut = 0
    for index in range(1, len(rows)):
        if rows[index - 1][1] - rows[index][1] > RESET_DROP_THRESHOLD_PCT:
            cut = index
    return rows[cut:]


def compute_forecast(observations: list[dict], now: datetime | None = None) -> dict:
    """Compute a burn-rate forecast for one (identity, window) quota_usage series."""
    now = now or datetime.now(timezone.utc)
    rows = []
    for observation in observations:
        observed_at = _parse(observation.get("observed_at") or "")
        used_pct = _used_pct(observation)
        if observed_at is None or used_pct is None:
            continue
        facts = (metered_view(observation)["signal"]).get("facts") or {}
        rows.append((observed_at, used_pct, facts.get("reset_at")))
    rows.sort(key=lambda row: row[0])
    rows = _current_window_rows(rows)

    base = {"observations_used": len(rows)}
    if len(rows) < 2:
        return {"status": "insufficient_history", **base}

    t0 = rows[0][0].timestamp()
    xs = [(r[0].timestamp() - t0) / 86400.0 for r in rows]
    ys = [r[1] for r in rows]
    n = len(rows)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return {"status": "insufficient_history", **base}
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom

    used_now = ys[-1]
    result = {
        "status": "ok",
        "observations_used": n,
        "used_pct": round(used_now, 2),
        "burn_rate_pct_per_day": round(slope, 3),
    }
    if used_now >= 100:
        result["status"] = "exhausted"
        result["projected_exhaustion_at"] = rows[-1][0].isoformat()
        result["days_to_exhaustion"] = 0.0
        return result
    if slope <= MIN_RATE_PCT_PER_DAY:
        result["status"] = "stable"
        result["projected_exhaustion_at"] = None
        result["days_to_exhaustion"] = None
        return result
    days_remaining = (100.0 - used_now) / slope
    if days_remaining < 0:
        result["status"] = "stable"
        result["projected_exhaustion_at"] = None
        result["days_to_exhaustion"] = None
        return result
    exhaustion_at = datetime.fromtimestamp(rows[-1][0].timestamp() + days_remaining * 86400.0, tz=timezone.utc)
    result["projected_exhaustion_at"] = exhaustion_at.isoformat()
    result["days_to_exhaustion"] = round(days_remaining, 3)
    result["reset_at"] = rows[-1][2]
    return result


def forecast_series(observations: list[dict]) -> list[dict]:
    """Split an identity's metered (quota_usage / cost_budget) observations into per-window series."""
    series = {}
    for observation in observations:
        if (observation.get("signal") or {}).get("type") not in ("quota_usage", "cost_budget"):
            continue
        series.setdefault((observation["signal"]["type"], *_window_key(observation)), []).append(observation)
    return list(series.values())


def series_window_key(series: list[dict]) -> tuple:
    return _window_key(series[0]) if series else (None, None, None)


def forecast_observation(options: dict, window_key: tuple, result: dict) -> dict:
    unit, kind, duration = window_key
    return base_observation(
        options,
        {
            "type": "quota_forecast",
            "unit": unit,
            "window": {"kind": kind, "duration": duration} if kind else None,
            "facts": {k: v for k, v in result.items()},
        },
        "inferred",
        "forecast",
    )
