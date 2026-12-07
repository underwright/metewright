"""Burn-rate forecast unit tests (gh-63)."""

from datetime import datetime, timedelta, timezone

from metewright.forecast import compute_forecast, forecast_observation, forecast_series, series_window_key
from metewright.probes import base_observation
from metewright.security import sanitize_observation
from metewright.validation import validate_observation


def _quota(days_ago, used, reset="2026-12-15T00:00:00Z", unit="percent", limit=100, provider="p", seat="s"):
    obs = base_observation(
        {"provider": provider, "account": "a", "seat": seat},
        {
            "type": "quota_usage",
            "unit": unit,
            "window": {"kind": "weekly", "duration": "P7D"},
            "facts": {"used": used, "limit": limit, "reset_at": reset},
        },
        "probe",
        "test",
    )
    obs["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return obs


def test_linear_projection():
    result = compute_forecast([_quota(1, 20), _quota(0, 60)])
    assert result["status"] == "ok"
    assert abs(result["burn_rate_pct_per_day"] - 40.0) < 0.5
    assert abs(result["days_to_exhaustion"] - 1.0) < 0.1
    assert result["projected_exhaustion_at"]


def test_insufficient_history_single_point():
    assert compute_forecast([_quota(0, 60)])["status"] == "insufficient_history"


def test_insufficient_history_empty():
    assert compute_forecast([])["status"] == "insufficient_history"


def test_reset_at_segments_to_latest_window():
    result = compute_forecast(
        [
            _quota(3, 40),
            _quota(2, 60),
            _quota(1, 5, reset="2026-12-08T00:00:00Z"),
            _quota(0, 15, reset="2026-12-08T00:00:00Z"),
        ]
    )
    assert result["status"] == "ok"
    assert abs(result["burn_rate_pct_per_day"] - 10.0) < 0.5
    assert result["days_to_exhaustion"] > 0


def test_reset_heuristic_without_reset_at():
    result = compute_forecast(
        [
            _quota(3, 40, reset=None),
            _quota(2, 60, reset=None),
            _quota(1, 5, reset=None),
            _quota(0, 15, reset=None),
        ]
    )
    assert result["status"] == "ok"
    assert result["burn_rate_pct_per_day"] > 0
    assert result["days_to_exhaustion"] > 0


def test_stable_when_not_burning():
    result = compute_forecast([_quota(2, 50), _quota(1, 50), _quota(0, 50)])
    assert result["status"] == "stable"
    assert result["projected_exhaustion_at"] is None


def test_exhausted_at_100():
    result = compute_forecast([_quota(1, 80), _quota(0, 100)])
    assert result["status"] == "exhausted"
    assert result["days_to_exhaustion"] == 0.0


def test_non_percent_unit_uses_limit_ratio():
    result = compute_forecast([_quota(1, 20, unit="requests", limit=100), _quota(0, 60, unit="requests", limit=100)])
    assert result["status"] == "ok"
    assert abs(result["burn_rate_pct_per_day"] - 40.0) < 0.5


def test_non_numeric_used_skipped():
    obs = _quota(0, 60)
    obs["signal"]["facts"]["used"] = "unknown"
    assert compute_forecast([obs, _quota(0, 61)])["status"] == "insufficient_history"


def test_forecast_series_splits_windows():
    obs = [
        _quota(1, 20, seat="s1"),
        _quota(0, 60, seat="s1"),
        _quota(1, 10, seat="s1", unit="requests", limit=1000),
    ]
    series = forecast_series(obs)
    assert len(series) == 2
    keys = {series_window_key(s) for s in series}
    assert ("percent", "weekly", "P7D") in keys and ("requests", "weekly", "P7D") in keys


def test_forecast_observation_validates():
    result = compute_forecast([_quota(1, 20), _quota(0, 60)])
    obs = forecast_observation({"provider": "p", "account": "a", "seat": "s"}, ("percent", "weekly", "P7D"), result)
    assert obs["signal"]["type"] == "quota_forecast"
    assert obs["provenance"]["kind"] == "inferred"
    assert validate_observation(sanitize_observation(obs)) == []
