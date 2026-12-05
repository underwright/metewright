from __future__ import annotations

from metewright.metrics import compute_metrics, replay_from_journal


def test_compute_metrics_empty_replay():
    replay = replay_from_journal([], "2026-12-05T00:00:00Z")
    doc = compute_metrics(replay)
    assert doc["schema_version"] == "metewright.metrics.v1"
    assert doc["facts"]["observation_count"] == 0
    assert doc["metrics"]["forecast_accuracy"]["status"] in {"unknown", "unmeasurable"}
    assert doc["metrics"]["decision_freshness"]["status"] in {"unknown", "unmeasurable"}


def test_compute_metrics_with_allocation_reports():
    replay = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-05T00:00:00Z",
        "observations": [],
        "decision_events": [],
        "forecast_evaluations": [],
        "allocation_events": [{"allocation_id": "a1"}],
        "consumption_reports": [
            {
                "allocation_id": "a1",
                "predicted_consumption": 10,
                "actual_consumption": 8,
                "exhausted_before_completion": False,
                "allocation_failure_avoided": True,
            },
            {
                "allocation_id": "a2",
                "predicted_consumption": 10,
                "actual_consumption": 12,
                "exhausted_before_completion": True,
                "allocation_failure_avoided": False,
            },
        ],
    }
    doc = compute_metrics(replay)
    cal = doc["metrics"]["allocation_calibration"]
    assert cal["status"] == "measured"
    assert cal["value"]["allocation_failure_rate"] == 0.5
    assert cal["value"]["allocation_failures_avoided_rate"] == 0.5
    assert cal["value"]["mean_consumption_calibration_error"] is not None


def test_compute_metrics_with_forecast_and_decisions():
    replay = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-05T01:00:00Z",
        "observations": [],
        "decision_events": [
            {"at": "2026-12-05T00:59:00Z", "freshness": "fresh"},
            {"at": "2026-12-05T00:10:00Z", "freshness": "stale"},
        ],
        "forecast_evaluations": [
            {
                "predicted_at": "2026-12-05T01:00:00Z",
                "observed_at": "2026-12-05T01:05:00Z",
                "outcome": "observed",
                "confidence": "high",
                "target": "reset",
                "tolerance_seconds": 600,
            },
            {
                "predicted_at": "2026-12-05T01:00:00Z",
                "outcome": "censored",
                "confidence": "low",
                "target": "exhaustion",
            },
        ],
        "allocation_events": [],
        "consumption_reports": [],
    }
    doc = compute_metrics(replay)
    assert doc["metrics"]["forecast_accuracy"]["status"] in {"measured", "unmeasurable", "unknown"}
    assert doc["metrics"]["decision_freshness"]["status"] == "measured"


def test_compute_metrics_negative_bad_replay():
    try:
        compute_metrics({"schema_version": "wrong"})
    except ValueError as e:
        assert "schema_version" in str(e)
    else:
        raise AssertionError("expected ValueError")
