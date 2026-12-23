#!/usr/bin/env python3
"""gh-190 validator: forecast calibration.

POS: backtest over synthetic recorded windows reproduces a stable,
model-pinned calibration artifact and the reference model clears the
quality floor. NEG: a deliberately degraded model (burn rate x3) is flagged
advisory-only, and a content-bearing field is rejected by name in the
artifact. Synthetic fixtures only.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from metewright.calibration import (  # noqa: E402
    backtest,
    calibration_status,
    validate_calibration_artifact,
)
from metewright.predict import MODEL, analyze_burn_rate, format_time, parse_time  # noqa: E402

NOW = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
FAILURES = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAILURES
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail and not ok else ""))
    FAILURES += 0 if ok else 1


def quota(seat, at, used, provider="claude"):
    return {
        "identity": {"provider": provider, "account": None, "seat": seat, "observer": None},
        "observed_at": format_time(at),
        "stale_after": format_time(at + timedelta(hours=6)),
        "provenance": {"kind": "measured", "source": "fixture"},
        "signal": {
            "type": "quota_usage",
            "facts": {
                "used": used,
                "limit": 100,
                "unit": "requests",
                "reset_at": format_time(NOW + timedelta(hours=5)),
            },
        },
    }


def linear_window(seat, provider, minutes=100):
    start = NOW - timedelta(minutes=minutes)
    return [quota(seat, start + timedelta(minutes=i), used=i, provider=provider) for i in range(minutes + 1)]


def degraded_model(observations, now, window=None, _scan=None):
    result = analyze_burn_rate(observations, now, window)
    prediction = result.get("prediction")
    if prediction and result.get("burn_rate_per_second"):
        early = now + (parse_time(prediction["exhausted_at"]) - now) / 3
        prediction = {**prediction, "exhausted_at": format_time(early)}
    return {**result, "prediction": prediction}


def main() -> int:
    observations = linear_window("seat-a", "claude") + linear_window("seat-b", "codex")
    artifact = backtest(observations, NOW)
    rerun = backtest(observations, NOW)

    check(
        "positive: artifact validates against the calibration contract", validate_calibration_artifact(artifact) == []
    )
    check("positive: artifact pins the forecast model version", artifact["model"] == MODEL, artifact["model"])
    check("positive: backtest reproduces byte-identically (deterministic replay)", artifact == rerun)
    check(
        "positive: reference model clears the quality floor",
        calibration_status(artifact, "claude")["status"] == "calibrated"
        and calibration_status(artifact, "claude")["advisory_only"] is False,
        str(artifact["providers"]),
    )
    check(
        "positive: report carries horizons and per-provider error",
        set(artifact["horizons"]) == {"next_reset", "h24", "window"}
        and set(artifact["providers"]) == {"claude", "codex"},
    )

    degraded = backtest(observations, NOW, model=degraded_model)
    status = calibration_status(degraded, "claude")
    check(
        "negative: degraded model is flagged advisory-only by the floor",
        status["status"] == "below_floor" and status["advisory_only"] is True,
        str(status),
    )

    tampered = json.loads(json.dumps(artifact))
    tampered["prompt"] = "content must never enter a calibration record"
    check(
        "negative: content-bearing field rejected by name",
        any("content_field_rejected" in e for e in validate_calibration_artifact(tampered)),
    )

    print(f"\nforecast_calibration: {FAILURES} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
