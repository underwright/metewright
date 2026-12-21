"""cost_budget capacity class unit tests (gh-155)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from metewright.derive import capacity_reading, derive_state, parse_time, quota_windows_document
from metewright.forecast import compute_forecast, forecast_series
from metewright.predict import analyze_burn_rate
from metewright.probes import base_observation
from metewright.validation import validate_observation

NOW = parse_time("2026-12-05T00:30:00Z")


def budget(spent, cap, observed_at="2026-12-05T00:00:00Z", currency="USD", unit="usd", reset_at="2026-12-31T00:00:00Z"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"o-budget-{observed_at}-{spent}",
        "idempotency_key": f"k-budget-{observed_at}-{spent}",
        "observed_at": observed_at,
        "stale_after": "2026-12-05T01:00:00Z",
        "identity": {"provider": "p", "account": "a", "seat": "s", "observer": {"node": "n", "harness": "h"}},
        "provenance": {"kind": "probe", "source": "test"},
        "signal": {
            "type": "cost_budget",
            "unit": unit,
            "window": {"kind": "monthly", "duration": "P1M"},
            "facts": {"spent": spent, "cap": cap, "reset_at": reset_at, "currency": currency},
        },
    }


def test_cost_budget_derives_same_semantics_as_quota():
    assert derive_state([budget(10.0, 50.0)], NOW)["state"] == "available"
    assert derive_state([budget(45.0, 50.0)], NOW)["state"] == "constrained"
    assert derive_state([budget(50.0, 50.0)], NOW)["state"] == "exhausted"
    assert derive_state([budget(60.0, 50.0)], NOW)["state"] == "exhausted"


def test_cost_budget_unknown_spend_stays_unknown():
    assert derive_state([budget(None, 50.0)], NOW)["state"] == "unknown"
    assert derive_state([budget(10.0, None)], NOW)["state"] == "unknown"
    assert capacity_reading(budget(None, 50.0))["used"] is None


def test_cost_budget_currency_normalized_lowercase():
    reading = capacity_reading(budget(1.0, 2.0, currency="EUR", unit="eur"))
    assert reading["unit"] == "eur"
    assert reading["signal_type"] == "cost_budget"


def test_exhausted_budget_restricts_seat_with_available_quota():
    quota = budget(10.0, 50.0)
    quota["signal"] = {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": "PT5H"},
        "facts": {"used": 10, "limit": 100, "reset_at": None},
    }
    quota["idempotency_key"] = "k-quota"
    assert derive_state([quota, budget(50.0, 50.0)], NOW)["state"] == "exhausted"


def test_quota_windows_document_surfaces_budget():
    windows = quota_windows_document([budget(12.0, 50.0)], NOW)
    entry = windows[0] if isinstance(windows, list) else windows["windows"][0]
    assert entry["signal_type"] == "cost_budget"
    assert entry["remaining"] == 38.0
    assert entry["unit"] == "usd"


def test_cost_budget_contract_validation():
    assert validate_observation(budget(1.0, 50.0)) == []
    assert validate_observation(budget(None, 50.0)) == []
    assert validate_observation(budget(1.0, -1.0))
    missing = budget(1.0, 50.0)
    del missing["signal"]["facts"]["cap"]
    assert validate_observation(missing)


def test_burn_rate_projects_time_to_cap():
    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    series = [
        budget(10.0 + 2.0 * i, 50.0, observed_at=(now - timedelta(hours=3 - i)).isoformat().replace("+00:00", "Z"))
        for i in range(4)
    ]
    for item in series:
        item["stale_after"] = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    prediction = analyze_burn_rate(series, now)["prediction"]
    assert prediction is not None
    hours = (parse_time(prediction["exhausted_at"]) - now).total_seconds() / 3600
    assert 16.5 <= hours <= 17.5


def test_forecast_series_projects_budget():
    def obs(days_ago, spent):
        item = base_observation(
            {"provider": "p", "account": "a", "seat": "s"},
            {
                "type": "cost_budget",
                "unit": "usd",
                "window": {"kind": "monthly", "duration": "P1M"},
                "facts": {"spent": spent, "cap": 100.0, "reset_at": "2027-01-01T00:00:00Z", "currency": "USD"},
            },
            "probe",
            "test",
        )
        item["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        return item

    series = forecast_series([obs(1, 20.0), obs(0, 60.0)])
    assert len(series) == 1
    result = compute_forecast(series[0])
    assert result["status"] == "ok"
    assert abs(result["days_to_exhaustion"] - 1.0) < 0.1
