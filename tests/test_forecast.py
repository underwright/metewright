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


def _credit(days_ago, remaining, expires_at, pool="signup"):
    obs = base_observation(
        {"provider": "p", "account": "a", "seat": "s"},
        {
            "type": "credit_balance",
            "unit": "credits",
            "window": {"kind": "unknown", "duration": None},
            "facts": {"remaining": remaining, "expires_at": expires_at, "pool": pool},
        },
        "probe",
        "test",
    )
    obs["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return obs


def test_credit_forecast_projects_unspent_evaporation():
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=3)).isoformat()
    from metewright.forecast import credit_forecast

    rows = credit_forecast([_credit(2, 130, expires), _credit(0, 120, expires)], now)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "evaporation_projected"
    assert abs(row["burn_rate_per_day"] - 5.0) < 0.1
    assert abs(row["projected_evaporation"] - 105.0) < 0.5
    assert "expire" in row["warning"] and "wasted" in row["warning"]


def test_credit_forecast_missing_expiry_stays_unknown():
    from metewright.forecast import credit_forecast

    row = credit_forecast([_credit(0, 120, None)])[0]
    assert row["status"] == "unknown_expiry"
    assert row["projected_evaporation"] is None
    assert "rollover is not assumed" in row["assumptions"][0]


def test_credit_forecast_single_reading_assumes_zero_burn_with_explicit_assumption():
    from metewright.forecast import credit_forecast

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=2)).isoformat()
    row = credit_forecast([_credit(0, 80, expires)], now)[0]
    assert row["status"] == "evaporation_projected"
    assert row["burn_rate_per_day"] is None
    assert row["projected_evaporation"] == 80.0
    assert "assumes zero burn" in row["assumptions"][0]


def test_credit_forecast_topup_resets_burn_history_within_same_grant():
    from metewright.forecast import credit_forecast

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=2)).isoformat()
    rows = [
        _credit(4, 100, expires),
        _credit(3, 150, expires),  # top-up: earlier burn is not part of this segment
        _credit(1, 140, expires),
    ]
    row = credit_forecast(rows, now)[0]
    assert abs(row["burn_rate_per_day"] - 5.0) < 0.1


def test_credit_forecast_expired_positive_balance_warns_as_evaporated():
    from metewright.forecast import credit_forecast

    now = datetime.now(timezone.utc)
    expired = (now - timedelta(hours=1)).isoformat()
    row = credit_forecast([_credit(0, 80, expired)], now)[0]
    assert row["status"] == "expired"
    assert row["projected_evaporation"] == 80.0
    assert "expired unused" in row["warning"]
