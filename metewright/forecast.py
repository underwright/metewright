"""Burn-rate + time-to-exhaustion forecasting over journaled quota_usage series.

Linear projection only (gh-63): least-squares slope over the current quota
window's observations, projected exhaustion at used=100% (or used=limit for
non-percent units). Reset boundaries are detected via facts.reset_at when
present, or a >30pt usage drop between consecutive points.
"""

import logging
from datetime import datetime, timezone

from metewright.probes import base_observation

log = logging.getLogger(__name__)

RESET_DROP_THRESHOLD_PCT = 30.0
MIN_RATE_PCT_PER_DAY = 0.01
PREDICTION_BUCKET_SECONDS = 600


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _used_pct(observation: dict) -> float | None:
    """Normalize a quota_usage observation to a 0-100+ utilization percent."""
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
    signal = observation.get("signal") or {}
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
        facts = (observation.get("signal") or {}).get("facts") or {}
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
        result["confidence"] = forecast_confidence(n)
        return result
    if slope <= MIN_RATE_PCT_PER_DAY:
        result["status"] = "stable"
        result["projected_exhaustion_at"] = None
        result["days_to_exhaustion"] = None
        result["confidence"] = forecast_confidence(n)
        return result
    days_remaining = (100.0 - used_now) / slope
    if days_remaining < 0:
        result["status"] = "stable"
        result["projected_exhaustion_at"] = None
        result["days_to_exhaustion"] = None
        result["confidence"] = forecast_confidence(n)
        return result
    exhaustion_at = datetime.fromtimestamp(rows[-1][0].timestamp() + days_remaining * 86400.0, tz=timezone.utc)
    result["projected_exhaustion_at"] = exhaustion_at.isoformat()
    result["days_to_exhaustion"] = round(days_remaining, 3)
    result["reset_at"] = rows[-1][2]
    result["confidence"] = forecast_confidence(n)
    return result


def forecast_confidence(observations_used: int) -> str:
    """Deterministic confidence tier for a burn-rate prediction.

    Evidence depth only: >=10 current-window points -> high, >=4 -> medium,
    otherwise low. Matches the metrics replay's confidence levels so journaled
    quota_forecast observations can be scored by evaluate_forecasts.
    """
    if observations_used >= 10:
        return "high"
    if observations_used >= 4:
        return "medium"
    return "low"


def forecast_series(observations: list[dict]) -> list[dict]:
    """Split an identity's quota_usage observations into per-window series."""
    series = {}
    for observation in observations:
        if (observation.get("signal") or {}).get("type") != "quota_usage":
            continue
        series.setdefault(_window_key(observation), []).append(observation)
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


def _latest_forecast_observation(observations: list[dict], window_key: tuple) -> dict | None:
    latest = None
    for observation in observations:
        if (observation.get("signal") or {}).get("type") != "quota_forecast":
            continue
        if _window_key(observation) != window_key:
            continue
        if latest is None or (observation.get("observed_at") or "") > (latest.get("observed_at") or ""):
            latest = observation
    return latest


def prediction_changed(latest_facts: dict, result: dict, bucket_seconds: int = PREDICTION_BUCKET_SECONDS) -> bool:
    """Whether a fresh forecast differs materially from the last journaled one.

    Compares status, reset_at, and projected_exhaustion_at quantized to
    `bucket_seconds` — slow drift in a least-squares projection would otherwise
    emit a new observation every cycle without saying anything new.
    """
    if latest_facts.get("status") != result.get("status"):
        return True
    if latest_facts.get("reset_at") != result.get("reset_at"):
        return True
    old = latest_facts.get("projected_exhaustion_at")
    new = result.get("projected_exhaustion_at")
    if old is None or new is None:
        return old != new
    old_dt, new_dt = _parse(old), _parse(new)
    if old_dt is None or new_dt is None:
        return old != new
    return abs((old_dt - new_dt).total_seconds()) > bucket_seconds


def emit_forecast_observations(store, now: datetime | None = None) -> int:
    """Journal quota_forecast observations for predictions that changed.

    Runs after a collect cycle: for every observed seat+window, recompute the
    deterministic forecast and journal it only when it differs from the last
    journaled forecast (emit-on-change). Returns the number journaled.
    """
    from metewright.ingest import ingest_validated

    now = now or datetime.now(timezone.utc)
    emitted = 0
    for provider, account, seat in sorted(store.seat_observations()):
        observations = store.observations_for_identity(provider, account, seat)
        options = {"provider": provider, "account": account, "seat": seat}
        for series in forecast_series(observations):
            key = series_window_key(series)
            result = compute_forecast(series, now)
            latest = _latest_forecast_observation(observations, key)
            if latest is not None:
                latest_facts = (latest.get("signal") or {}).get("facts") or {}
                if not prediction_changed(latest_facts, result):
                    continue
            outcome = ingest_validated(store, forecast_observation(options, key, result))
            if outcome["accepted"]:
                emitted += 1
    return emitted
