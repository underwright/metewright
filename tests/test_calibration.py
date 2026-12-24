from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from metewright.calibration import (
    backtest,
    calibration_status,
    validate_calibration_artifact,
)
from metewright.predict import MODEL, analyze_burn_rate, format_time

NOW = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def quota(seat, at, used, limit=100, reset_hours=5, provider="claude"):
    return {
        "identity": {"provider": provider, "account": None, "seat": seat, "observer": None},
        "observed_at": format_time(at),
        "stale_after": format_time(at + timedelta(hours=6)),
        "provenance": {"kind": "measured", "source": "fixture"},
        "signal": {
            "type": "quota_usage",
            "facts": {
                "used": used,
                "limit": limit,
                "unit": "requests",
                "reset_at": format_time(NOW + timedelta(hours=reset_hours)),
            },
        },
    }


def linear_window(seat="seat-a", provider="claude", rate_per_min=1, minutes=100):
    """Used grows linearly to exhaustion at `minutes` from the window start."""
    start = NOW - timedelta(minutes=minutes)
    return [
        quota(seat, start + timedelta(minutes=i), used=i * rate_per_min, provider=provider) for i in range(minutes + 1)
    ]


def test_backtest_scores_linear_window_with_low_error():
    artifact = backtest(linear_window(), NOW)
    assert validate_calibration_artifact(artifact) == []
    assert artifact["model"] == MODEL
    assert artifact["n"] > 10
    assert artifact["mape"] is not None and artifact["mape"] < 0.2
    assert artifact["providers"]["claude"]["n"] == artifact["n"]
    assert set(artifact["horizons"]) == {"next_reset", "h24", "window"}


def test_backtest_is_deterministic_apart_from_generated_at():
    observations = linear_window()
    first = backtest(observations, NOW)
    second = backtest(observations, NOW)
    assert first == second


def degraded_model(observations, now, window=None, _scan=None):
    """Burn rate x3: predicts exhaustion 3x too early (large MAPE, negative bias)."""
    result = analyze_burn_rate(observations, now, window)
    prediction = result.get("prediction")
    if prediction and result.get("burn_rate_per_second"):
        from metewright.predict import parse_time

        early = now + (parse_time(prediction["exhausted_at"]) - now) / 3
        prediction = {**prediction, "exhausted_at": format_time(early)}
    return {**result, "prediction": prediction}


def test_degraded_model_fails_quality_floor():
    observations = linear_window()
    good = backtest(observations, NOW)
    bad = backtest(observations, NOW, model=degraded_model)
    assert calibration_status(good, "claude")["advisory_only"] is False
    status = calibration_status(bad, "claude")
    assert status["status"] == "below_floor" and status["advisory_only"] is True
    assert bad["mape"] > good["mape"]


def test_stale_model_and_missing_artifact_are_advisory():
    assert calibration_status(None, "claude")["advisory_only"] is True
    stale = backtest(linear_window(), NOW)
    stale["model"] = "deterministic-burn-rate/v0"
    verdict = calibration_status(stale, "claude")
    assert verdict["status"] == "stale_model" and verdict["advisory_only"] is True
    empty = backtest([], NOW)
    assert calibration_status(empty, "claude")["status"] == "no_samples"


def test_content_bearing_fields_rejected_by_name():
    artifact = backtest(linear_window(), NOW)
    for field in ("prompt", "score", "transcript"):
        bad = json.loads(json.dumps(artifact))
        bad[field] = "must not be here"
        assert any("content_field_rejected" in e for e in validate_calibration_artifact(bad)), field
    unknown = json.loads(json.dumps(artifact))
    unknown["surprise"] = 1
    assert any("unknown calibration field" in e for e in validate_calibration_artifact(unknown))


def test_schema_copies_match_and_artifact_conforms():
    import jsonschema

    repo_schema = json.loads((ROOT / "schemas" / "calibration.schema.json").read_text())
    package_schema = json.loads((ROOT / "metewright" / "schemas" / "calibration.schema.json").read_text())
    assert repo_schema == package_schema
    jsonschema.Draft202012Validator(repo_schema).validate(backtest(linear_window(), NOW))
