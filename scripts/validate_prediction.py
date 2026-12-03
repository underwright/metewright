#!/usr/bin/env python3
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.derive import snapshot_document  # noqa: E402
from metewright.predict import analyze_burn_rate, learn_reset_cadence  # noqa: E402


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota(observed_at, used, reset_at, suffix, stale_minutes=90):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-prediction-{suffix}",
        "idempotency_key": f"prediction/{suffix}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "test-node", "harness": "test-harness"},
        },
        "provenance": {"kind": "probe", "source": "prediction-fixture"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=stale_minutes)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": float(used), "limit": 100.0, "reset_at": iso(reset_at)},
        },
    }


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    reset_at = now + timedelta(hours=12)
    regular = [
        quota(now - timedelta(hours=3), 35, reset_at, "regular-1"),
        quota(now - timedelta(hours=2), 40, reset_at, "regular-2"),
        quota(now - timedelta(hours=1), 45, reset_at, "regular-3"),
        quota(now - timedelta(minutes=30), 47.5, reset_at, "regular-4"),
        quota(now, 50, reset_at, "regular-5"),
    ]
    analysis = analyze_burn_rate(regular, now)
    prediction = analysis["prediction"]
    delta = None
    if prediction:
        delta = (datetime.fromisoformat(prediction["exhausted_at"].replace("Z", "+00:00")) - now).total_seconds() / 3600
    regular_ok = (
        prediction is not None
        and delta is not None
        and 9.75 <= delta <= 10.25
        and prediction["confidence"] == "high"
        and prediction["basis"] == "inferred"
        and prediction["model"] == "deterministic-burn-rate/v1"
    )
    failures += not report(
        "positive: regular burn produces accurate labeled exhaustion prediction", regular_ok, f"delta={delta}"
    )

    schema = json.loads((ROOT / "schemas" / "snapshot.schema.json").read_text())
    snapshot = snapshot_document(("claude", "work", "primary"), regular, now)
    schema_errors = sorted(
        error.message for error in Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(snapshot)
    )
    failures += not report(
        "positive: snapshot embeds schema-valid inference prediction",
        snapshot.get("prediction") is not None and not schema_errors,
        "; ".join(schema_errors),
    )

    sparse = [
        quota(now - timedelta(hours=5), 10, reset_at, "sparse-1"),
        quota(now, 60, reset_at, "sparse-2"),
    ]
    sparse_analysis = analyze_burn_rate(sparse, now)
    sparse_ok = (
        sparse_analysis["prediction"] is None
        and sparse_analysis["confidence"] == "low"
        and any("insufficient" in item for item in sparse_analysis["assumptions"])
    )
    failures += not report(
        "negative: sparse cold-start history produces no prediction rather than garbage",
        sparse_ok,
        str(sparse_analysis),
    )

    cadence_observations = []
    for index in range(5):
        cycle_reset = now + timedelta(hours=5 * (index + 1))
        cadence_observations.append(
            quota(now - timedelta(hours=index * 5), 10 + index, cycle_reset, f"cadence-{index}")
        )
    cadence = learn_reset_cadence(cadence_observations)
    cadence_ok = cadence is not None and abs(cadence["seconds"] - 5 * 3600) <= 60 and cadence["confidence"] == "high"
    failures += not report("positive: reset-window learning converges on repeating cadence", cadence_ok, str(cadence))

    stale = [quota(now - timedelta(hours=3), 10, reset_at, "stale-1", stale_minutes=60)]
    stale_analysis = analyze_burn_rate(stale, now)
    failures += not report(
        "negative: stale quota evidence cannot drive a fresh prediction",
        stale_analysis["prediction"] is None and "latest quota evidence is stale" in stale_analysis["assumptions"],
        str(stale_analysis),
    )

    if failures:
        print(f"FAIL: {failures} prediction validation case(s) failed")
        return 1
    print("PASS: all prediction validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
