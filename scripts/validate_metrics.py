#!/usr/bin/env python3
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.metrics import compute_metrics  # noqa: E402
from metewright.validation import validate_observation  # noqa: E402


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def load_fixture():
    return json.loads((ROOT / "examples" / "metrics" / "valid-replay.json").read_text(encoding="utf-8"))


def main():
    failures = 0
    replay = load_fixture()
    output = compute_metrics(replay)
    metrics = output["metrics"]

    positive_exact = (
        output["schema_version"] == "metewright.metrics.v1"
        and output["facts"]["observation_count"] == 3
        and metrics["forecast_accuracy"]["value"] == 0.5
        and metrics["forecast_accuracy"]["by_confidence"]["high"]["evaluated"] == 2
        and metrics["forecast_accuracy"]["by_confidence"]["medium"]["false_alarms"] == 1
        and metrics["forecast_accuracy"]["by_confidence"]["low"]["status"] == "unmeasurable"
        and metrics["decision_freshness"]["value"] == 0.75
        and metrics["decision_freshness"]["fresh"] == 3
        and metrics["reset_window_utilization"]["value"] == 0.87
    )
    failures += not report(
        "positive: synthetic replay produces expected forecast, freshness, and utilization values",
        positive_exact,
        json.dumps(
            {
                "forecast": metrics["forecast_accuracy"]["value"],
                "freshness": metrics["decision_freshness"]["value"],
                "utilization": metrics["reset_window_utilization"]["value"],
            }
        ),
    )

    distinctions_ok = (
        isinstance(output["facts"], dict)
        and metrics["forecast_accuracy"]["value_kind"] == "derived"
        and metrics["decision_freshness"]["value_kind"] == "derived"
        and metrics["reset_window_utilization"]["value_kind"] == "derived"
    )
    failures += not report(
        "positive: metrics output distinguishes factual inputs from derived calculations", distinctions_ok
    )

    observation_errors = [
        error for observation in replay["observations"] for error in validate_observation(observation)
    ]
    failures += not report(
        "positive: replay observations use the normal observation contract",
        not observation_errors,
        "; ".join(observation_errors),
    )

    allocation = metrics["allocation_calibration"]
    allocation_unknown_ok = (
        allocation["status"] == "unmeasurable"
        and allocation["value"] is None
        and allocation["value_kind"] == "unknown"
        and "not measurable" in allocation["reason"]
    )
    failures += not report(
        "negative: missing allocation leases and consumption reports are unmeasurable, not zero",
        allocation_unknown_ok,
        json.dumps(allocation),
    )

    sparse = copy.deepcopy(replay)
    sparse["observations"] = []
    sparse["decision_events"] = []
    sparse["forecast_evaluations"] = []
    sparse_metrics = compute_metrics(sparse)["metrics"]
    sparse_ok = all(
        sparse_metrics[name]["status"] == "unmeasurable" and sparse_metrics[name]["value"] is None
        for name in ["forecast_accuracy", "decision_freshness", "reset_window_utilization"]
    )
    failures += not report(
        "negative: insufficient evidence remains explicit unknown rather than false zero",
        sparse_ok,
        json.dumps({name: sparse_metrics[name]["status"] for name in sparse_metrics}),
    )

    malformed = copy.deepcopy(replay)
    malformed["forecast_evaluations"][0]["confidence"] = "certain"
    try:
        compute_metrics(malformed)
    except ValueError as exc:
        malformed_ok = "confidence" in str(exc)
        malformed_detail = str(exc)
    else:
        malformed_ok = False
        malformed_detail = "invalid confidence accepted"
    failures += not report("negative: malformed forecast evaluation is rejected", malformed_ok, malformed_detail)

    malformed_observation = copy.deepcopy(replay)
    malformed_observation["observations"][0]["signal"]["facts"]["used"] = "87"
    try:
        compute_metrics(malformed_observation)
    except ValueError as exc:
        malformed_observation_ok = "observations[0] is invalid" in str(exc)
        malformed_observation_detail = str(exc)
    else:
        malformed_observation_ok = False
        malformed_observation_detail = "invalid quota observation accepted"
    failures += not report(
        "negative: malformed replay observation is rejected",
        malformed_observation_ok,
        malformed_observation_detail,
    )

    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "metewright.db")
        positive_cli = subprocess.run(
            [
                sys.executable,
                "-m",
                "metewright",
                "metrics",
                "--db",
                db_path,
                "--replay",
                str(ROOT / "examples" / "metrics" / "valid-replay.json"),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        cli_json_ok = False
        if positive_cli.returncode == 0:
            try:
                cli_output = json.loads(positive_cli.stdout)
                cli_json_ok = cli_output["metrics"]["reset_window_utilization"]["value"] == 0.87
            except (json.JSONDecodeError, KeyError):
                cli_json_ok = False
        failures += not report(
            "positive: metrics CLI replays a fixture and emits machine-readable JSON",
            positive_cli.returncode == 0 and cli_json_ok,
            positive_cli.stderr.strip(),
        )

        bad_path = Path(tmp) / "bad-replay.json"
        bad_path.write_text(json.dumps(malformed), encoding="utf-8")
        negative_cli = subprocess.run(
            [sys.executable, "-m", "metewright", "metrics", "--db", db_path, "--replay", str(bad_path)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        failures += not report(
            "negative: metrics CLI exits non-zero for invalid replay input",
            negative_cli.returncode != 0 and "FAIL metrics:" in negative_cli.stderr,
            negative_cli.stderr.strip(),
        )

    if failures:
        print(f"FAIL: {failures} metrics validation case(s) failed")
        return 1
    print("PASS: all metrics validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
