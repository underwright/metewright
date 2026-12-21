from __future__ import annotations

import tempfile
from pathlib import Path

from metewright.metrics import compute_metrics, replay_from_journal
from metewright.store import SqliteStore


def test_compute_metrics_empty_replay():
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(Path(tmp) / "empty.db")
        replay = replay_from_journal(store, "2026-12-05T00:00:00Z")
        store.close()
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


def test_compute_metrics_validation_and_branches():
    # bad root
    try:
        compute_metrics([])
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")

    # bad observation in replay
    bad = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-05T00:00:00Z",
        "observations": [{"bad": True}],
        "decision_events": [],
        "forecast_evaluations": [],
        "allocation_events": [],
        "consumption_reports": [],
    }
    try:
        compute_metrics(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")

    # decision freshness unknown + forecast false alarm
    replay = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-05T01:00:00Z",
        "observations": [],
        "decision_events": [
            {"at": "2026-12-05T00:59:00Z", "freshness": "unknown"},
        ],
        "forecast_evaluations": [
            {
                "predicted_at": "2026-12-05T01:00:00Z",
                "outcome": "false_alarm",
                "confidence": "medium",
                "target": "exhaustion",
                "tolerance_seconds": 600,
            },
        ],
        "allocation_events": [],
        "consumption_reports": [],
    }
    doc = compute_metrics(replay)
    assert doc["metrics"]["forecast_accuracy"]["status"] == "measured"
    assert doc["metrics"]["decision_freshness"]["status"] == "measured"


def test_compute_metrics_reset_window_utilization():
    replay = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-06T00:00:00Z",
        "observations": [
            {
                "schema_version": "metewright.observation.v1",
                "observation_id": "o1",
                "idempotency_key": "k1",
                "observed_at": "2026-12-05T00:00:00Z",
                "stale_after": "2026-12-05T02:00:00Z",
                "identity": {
                    "provider": "claude",
                    "account": "work",
                    "seat": "primary",
                    "observer": {"node": "n", "harness": "h"},
                },
                "provenance": {"kind": "probe", "source": "test"},
                "signal": {
                    "type": "quota_usage",
                    "unit": "requests",
                    "window": {"kind": "rolling", "duration": "PT5H"},
                    "facts": {"used": 50, "limit": 100, "reset_at": "2026-12-05T01:00:00Z"},
                },
            },
            {
                "schema_version": "metewright.observation.v1",
                "observation_id": "o2",
                "idempotency_key": "k2",
                "observed_at": "2026-12-05T00:30:00Z",
                "stale_after": "2026-12-05T02:00:00Z",
                "identity": {
                    "provider": "claude",
                    "account": "work",
                    "seat": "primary",
                    "observer": {"node": "n", "harness": "h"},
                },
                "provenance": {"kind": "probe", "source": "test"},
                "signal": {
                    "type": "quota_usage",
                    "unit": "requests",
                    "window": {"kind": "rolling", "duration": "PT5H"},
                    "facts": {"used": 80, "limit": 100, "reset_at": "2026-12-05T01:00:00Z"},
                },
            },
        ],
        "decision_events": [],
        "forecast_evaluations": [],
        "allocation_events": [],
        "consumption_reports": [],
    }
    doc = compute_metrics(replay)
    util = doc["metrics"]["reset_window_utilization"]
    assert util["status"] in {"measured", "unmeasurable", "unknown"}


def test_compute_metrics_more_validation_errors():
    base = {
        "schema_version": "metewright.metrics-replay.v1",
        "generated_at": "2026-12-05T01:00:00Z",
        "observations": [],
        "decision_events": [],
        "forecast_evaluations": [],
        "allocation_events": [],
        "consumption_reports": [],
    }
    bads = [
        {**base, "decision_events": ["nope"]},
        {**base, "decision_events": [{"at": "2026-12-05T00:00:00Z", "freshness": "bad"}]},
        {**base, "forecast_evaluations": ["nope"]},
        {
            **base,
            "forecast_evaluations": [
                {
                    "confidence": "bad",
                    "target": "exhaustion",
                    "predicted_at": "2026-12-05T00:00:00Z",
                    "outcome": "censored",
                }
            ],
        },
        {
            **base,
            "forecast_evaluations": [
                {"confidence": "high", "target": "bad", "predicted_at": "2026-12-05T00:00:00Z", "outcome": "censored"}
            ],
        },
        {
            **base,
            "forecast_evaluations": [
                {"confidence": "high", "target": "reset", "predicted_at": "2026-12-05T00:00:00Z", "outcome": "bad"}
            ],
        },
        {
            **base,
            "forecast_evaluations": [
                {"confidence": "high", "target": "reset", "predicted_at": "2026-12-05T00:00:00Z", "outcome": "observed"}
            ],
        },
        {
            **base,
            "forecast_evaluations": [
                {
                    "confidence": "high",
                    "target": "reset",
                    "predicted_at": "2026-12-05T00:00:00Z",
                    "outcome": "censored",
                    "tolerance_seconds": -1,
                }
            ],
        },
    ]
    for replay in bads:
        try:
            compute_metrics(replay)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {replay}")
