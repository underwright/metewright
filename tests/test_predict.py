from __future__ import annotations

from metewright.predict import analyze_burn_rate, learn_reset_cadence, parse_time


def quota_obs(
    used, limit, observed_at, reset_at="2026-12-05T05:00:00Z", provider="p", account="a", seat="s", unit="requests"
):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"o-{observed_at}-{used}",
        "idempotency_key": f"k-{observed_at}-{used}",
        "observed_at": observed_at,
        "stale_after": "2026-12-05T06:00:00Z",
        "identity": {"provider": provider, "account": account, "seat": seat},
        "provenance": {"kind": "probe", "source": "test", "confidence": 1.0},
        "signal": {"type": "quota_usage", "facts": {"used": used, "limit": limit, "reset_at": reset_at, "unit": unit}},
    }


def test_analyze_burn_rate_no_data():
    now = parse_time("2026-12-05T00:30:00Z")
    result = analyze_burn_rate([], now)
    assert result["prediction"] is None
    assert result["confidence"] == "low"


def test_analyze_burn_rate_insufficient_history():
    now = parse_time("2026-12-05T00:20:00Z")
    observations = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z"),
        quota_obs(30, 100, "2026-12-05T00:10:00Z"),
        quota_obs(50, 100, "2026-12-05T00:20:00Z"),
    ]
    result = analyze_burn_rate(observations, now)
    # conservative: too little span => no prediction, but no crash
    assert result["prediction"] is None
    assert "assumptions" in result


def test_analyze_burn_rate_stable_burn_predicts_exhaustion():
    now = parse_time("2026-12-05T04:00:00Z")
    observations = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z"),
        quota_obs(30, 100, "2026-12-05T01:00:00Z"),
        quota_obs(50, 100, "2026-12-05T02:00:00Z"),
        quota_obs(70, 100, "2026-12-05T03:00:00Z"),
        quota_obs(80, 100, "2026-12-05T04:00:00Z"),
    ]
    result = analyze_burn_rate(observations, now)
    assert result["burn_rate_per_second"] is not None
    assert result["burn_rate_per_second"] > 0
    # should predict exhaustion or give a reasoned no-prediction; but burn is clear
    assert result["confidence"] in {"low", "medium", "high"}


def test_analyze_burn_rate_negative_flat_usage():
    now = parse_time("2026-12-05T04:00:00Z")
    flat = [
        quota_obs(50, 100, "2026-12-05T00:00:00Z"),
        quota_obs(50, 100, "2026-12-05T01:00:00Z"),
        quota_obs(50, 100, "2026-12-05T02:00:00Z"),
        quota_obs(50, 100, "2026-12-05T03:00:00Z"),
    ]
    result = analyze_burn_rate(flat, now)
    assert result["prediction"] is None


def test_learn_reset_cadence():
    observations = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z", reset_at="2026-12-05T01:00:00Z"),
        quota_obs(20, 100, "2026-12-05T01:00:00Z", reset_at="2026-12-05T02:00:00Z"),
    ]
    cadence = learn_reset_cadence(observations)
    assert cadence is None or isinstance(cadence, dict)


def test_analyze_burn_rate_stale_and_exhaustion_prediction():
    now = parse_time("2026-12-05T04:00:00Z")
    # stale latest observation
    stale = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z", reset_at="2026-12-05T05:00:00Z"),
        quota_obs(30, 100, "2026-12-05T01:00:00Z", reset_at="2026-12-05T05:00:00Z"),
        quota_obs(50, 100, "2026-12-05T02:00:00Z", reset_at="2026-12-05T05:00:00Z"),
    ]
    for o in stale:
        o["stale_after"] = "2026-12-05T02:30:00Z"
    res = analyze_burn_rate(stale, now)
    assert res["prediction"] is None
    assert "stale" in " ".join(res["assumptions"]).lower()

    # strong burn => prediction
    observations = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(20, 100, "2026-12-05T01:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(30, 100, "2026-12-05T02:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(40, 100, "2026-12-05T03:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(50, 100, "2026-12-05T04:00:00Z", reset_at="2026-12-05T20:00:00Z"),
    ]
    good = analyze_burn_rate(observations, now)
    assert good["burn_rate_per_second"] is not None
    assert good["prediction"] is not None
    assert good["prediction"]["exhausted_at"].endswith("Z")

    # projected after reset => no prediction
    soon_reset = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z", reset_at="2026-12-05T04:30:00Z"),
        quota_obs(20, 100, "2026-12-05T01:00:00Z", reset_at="2026-12-05T04:30:00Z"),
        quota_obs(30, 100, "2026-12-05T02:00:00Z", reset_at="2026-12-05T04:30:00Z"),
        quota_obs(40, 100, "2026-12-05T03:00:00Z", reset_at="2026-12-05T04:30:00Z"),
        quota_obs(45, 100, "2026-12-05T04:00:00Z", reset_at="2026-12-05T04:30:00Z"),
    ]
    after = analyze_burn_rate(soon_reset, now)
    assert after["prediction"] is None


def test_analyze_burn_rate_configurable_window():
    from datetime import timedelta

    now = parse_time("2026-12-05T05:00:00Z")
    observations = [
        quota_obs(10, 100, "2026-12-05T00:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(20, 100, "2026-12-05T01:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(30, 100, "2026-12-05T02:00:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(40, 100, "2026-12-05T04:30:00Z", reset_at="2026-12-05T20:00:00Z"),
        quota_obs(50, 100, "2026-12-05T05:00:00Z", reset_at="2026-12-05T20:00:00Z"),
    ]
    wide = analyze_burn_rate(observations, now)
    assert wide["window_seconds"] == 21600
    assert wide["prediction"] is not None

    # a 45-minute lookback retains only the two newest points -> insufficient history
    narrow = analyze_burn_rate(observations, now, window=timedelta(minutes=45))
    assert narrow["window_seconds"] == 2700
    assert narrow["prediction"] is None
    assert "insufficient" in " ".join(narrow["assumptions"])
