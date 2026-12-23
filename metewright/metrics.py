from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from metewright.derive import CAPACITY_SIGNAL_TYPES, METERED_SIGNAL_TYPES, observation_state
from metewright.evidence import metered_view
from metewright.validation import validate_observation

REPLAY_SCHEMA = "metewright.metrics-replay.v1"
METRICS_SCHEMA = "metewright.metrics.v1"
CONFIDENCE_LEVELS = ("low", "medium", "high")
FORECAST_EVALUATION_TOLERANCE_SECONDS = 3600


def parse_time(value, path):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{path} must be an RFC3339 timestamp string")
    try:
        return _parse_iso_cached(value)
    except ValueError as exc:
        raise ValueError(f"{path} must be an RFC3339 timestamp: {value}") from exc


@lru_cache(maxsize=262144)
def _parse_iso_cached(value: str):
    # Same reasoning as derive._parse_iso_cached: reset-window and freshness
    # scans re-parse the same observation timestamps several times per request.
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def require_list(document, field):
    value = document.get(field, [])
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    return value


def validate_replay(document, *, deep_validate_observations=True):
    """Structural validation of a replay document.

    deep_validate_observations runs full JSON-schema validation on every
    observation. Keep it enabled for external replay files (untrusted input);
    pass False when the replay was built from the local journal, whose rows
    were already schema-validated at ingest time — re-validating them on every
    metrics request is redundant work that scales linearly with journal size.
    """
    if not isinstance(document, dict):
        raise ValueError("metrics replay root must be an object")
    if document.get("schema_version") != REPLAY_SCHEMA:
        raise ValueError(f"schema_version must be {REPLAY_SCHEMA}")
    generated_at = parse_time(document.get("generated_at"), "generated_at")
    observations = require_list(document, "observations")
    decision_events = require_list(document, "decision_events")
    forecast_evaluations = require_list(document, "forecast_evaluations")
    allocation_events = require_list(document, "allocation_events")
    consumption_reports = require_list(document, "consumption_reports")
    if deep_validate_observations:
        for index, observation in enumerate(observations):
            errors = validate_observation(observation)
            if errors:
                raise ValueError(f"observations[{index}] is invalid: " + "; ".join(errors))
    for index, event in enumerate(decision_events):
        if not isinstance(event, dict):
            raise ValueError(f"decision_events[{index}] must be an object")
        parse_time(event.get("at"), f"decision_events[{index}].at")
        if event.get("freshness") not in {"fresh", "stale", "unknown"}:
            raise ValueError(f"decision_events[{index}].freshness must be fresh, stale, or unknown")
    for index, evaluation in enumerate(forecast_evaluations):
        if not isinstance(evaluation, dict):
            raise ValueError(f"forecast_evaluations[{index}] must be an object")
        if evaluation.get("confidence") not in CONFIDENCE_LEVELS:
            raise ValueError(f"forecast_evaluations[{index}].confidence must be low, medium, or high")
        if evaluation.get("target") not in {"exhaustion", "reset"}:
            raise ValueError(f"forecast_evaluations[{index}].target must be exhaustion or reset")
        parse_time(evaluation.get("predicted_at"), f"forecast_evaluations[{index}].predicted_at")
        if evaluation.get("outcome") not in {"observed", "false_alarm", "censored"}:
            raise ValueError(f"forecast_evaluations[{index}].outcome must be observed, false_alarm, or censored")
        if evaluation["outcome"] == "observed":
            parse_time(evaluation.get("observed_at"), f"forecast_evaluations[{index}].observed_at")
        tolerance = evaluation.get("tolerance_seconds", 3600)
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or tolerance < 0:
            raise ValueError(f"forecast_evaluations[{index}].tolerance_seconds must be a non-negative number")
    return {
        "generated_at": generated_at,
        "observations": observations,
        "decision_events": decision_events,
        "forecast_evaluations": forecast_evaluations,
        "allocation_events": allocation_events,
        "consumption_reports": consumption_reports,
    }


def unknown_metric(reason, input_facts):
    return {
        "status": "unmeasurable",
        "value_kind": "unknown",
        "value": None,
        "reason": reason,
        "input_facts": input_facts,
    }


def forecast_accuracy(evaluations):
    facts = {"forecast_evaluation_count": len(evaluations)}
    if not evaluations:
        return unknown_metric("no exported forecast evaluations", facts)
    grouped = defaultdict(lambda: {"correct": 0, "incorrect": 0, "censored": 0, "errors": [], "false_alarms": 0})
    for evaluation in evaluations:
        bucket = grouped[evaluation["confidence"]]
        if evaluation["outcome"] == "censored":
            bucket["censored"] += 1
            continue
        if evaluation["outcome"] == "false_alarm":
            bucket["incorrect"] += 1
            bucket["false_alarms"] += 1
            continue
        predicted_at = parse_time(evaluation["predicted_at"], "forecast_evaluations.predicted_at")
        observed_at = parse_time(evaluation["observed_at"], "forecast_evaluations.observed_at")
        tolerance = evaluation.get("tolerance_seconds", 3600)
        error = abs((observed_at - predicted_at).total_seconds())
        bucket["errors"].append(error)
        if error <= tolerance:
            bucket["correct"] += 1
        else:
            bucket["incorrect"] += 1
    by_confidence = {}
    for confidence in CONFIDENCE_LEVELS:
        bucket = grouped.get(confidence)
        if bucket is None:
            by_confidence[confidence] = {"status": "unmeasurable", "value": None, "reason": "no evaluations"}
            continue
        total = bucket["correct"] + bucket["incorrect"]
        if total == 0:
            by_confidence[confidence] = {"status": "unmeasurable", "value": None, "reason": "all evaluations censored"}
            continue
        by_confidence[confidence] = {
            "status": "measured",
            "value": bucket["correct"] / total,
            "correct": bucket["correct"],
            "incorrect": bucket["incorrect"],
            "false_alarms": bucket["false_alarms"],
            "censored": bucket["censored"],
            "evaluated": total,
            "mean_absolute_error_seconds": (
                sum(bucket["errors"]) / len(bucket["errors"]) if bucket["errors"] else None
            ),
        }
    measured = [item for item in by_confidence.values() if item["status"] == "measured"]
    correct = sum(item["correct"] for item in measured)
    total = sum(item["evaluated"] for item in measured)
    return {
        "status": "measured" if total else "unmeasurable",
        "value_kind": "derived",
        "value": correct / total if total else None,
        "correct": correct,
        "evaluated": total,
        "by_confidence": by_confidence,
        "input_facts": facts,
    }


def decision_freshness(events):
    facts = {"decision_event_count": len(events)}
    if not events:
        return unknown_metric("no exported API/pick decision events", facts)
    fresh = sum(1 for event in events if event["freshness"] == "fresh")
    stale = sum(1 for event in events if event["freshness"] == "stale")
    unknown = len(events) - fresh - stale
    return {
        "status": "measured",
        "value_kind": "derived",
        "value": fresh / len(events),
        "fresh": fresh,
        "stale": stale,
        "unknown": unknown,
        "decisions": len(events),
        "input_facts": facts,
    }


def quota_window_key(observation):
    observation = metered_view(observation) or observation
    identity = observation.get("identity", {})
    signal = observation.get("signal", {})
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    return (
        identity.get("provider"),
        identity.get("account"),
        identity.get("seat"),
        signal.get("unit"),
        window.get("kind"),
        window.get("duration"),
        facts.get("limit_kind"),
        facts.get("model"),
        signal.get("type"),
        facts.get("label"),
        facts.get("reset_at"),
    )


def reset_window_utilization(observations, generated_at):
    facts = {"quota_observation_count": 0, "completed_window_count": 0}
    windows = defaultdict(list)
    for observation in observations:
        if not isinstance(observation, dict) or observation.get("signal", {}).get("type") not in METERED_SIGNAL_TYPES:
            continue
        normalized = metered_view(observation)
        signal_facts = normalized["signal"].get("facts", {})
        used = signal_facts.get("used")
        limit = signal_facts.get("limit")
        reset_at = signal_facts.get("reset_at")
        if not isinstance(used, (int, float)) or not isinstance(limit, (int, float)) or limit <= 0 or not reset_at:
            continue
        facts["quota_observation_count"] += 1
        windows[quota_window_key(normalized)].append(normalized)
    completed = []
    for key, group in windows.items():
        reset_at = parse_time(key[-1], "observations.signal.facts.reset_at")
        before_reset = [
            observation for observation in group if parse_time(observation["observed_at"], "observed_at") <= reset_at
        ]
        if reset_at > generated_at or not before_reset:
            continue
        final = sorted(before_reset, key=lambda item: parse_time(item["observed_at"], "observed_at"))[-1]
        final_facts = final["signal"]["facts"]
        utilization = max(0.0, min(1.0, final_facts["used"] / final_facts["limit"]))
        completed.append(
            {
                "identity": {
                    "provider": key[0],
                    "account": key[1],
                    "seat": key[2],
                },
                "reset_at": key[-1],
                "utilization": utilization,
                "final_used": final_facts["used"],
                "limit": final_facts["limit"],
                "final_observed_at": final["observed_at"],
            }
        )
    facts["completed_window_count"] = len(completed)
    if not completed:
        return unknown_metric("no completed reset windows with sufficient usage facts", facts)
    value = sum(item["utilization"] for item in completed) / len(completed)
    return {
        "status": "measured",
        "value_kind": "derived",
        "value": value,
        "windows": sorted(completed, key=lambda item: (item["reset_at"], item["identity"]["provider"] or "")),
        "input_facts": facts,
    }


def allocation_metrics(events, reports):
    facts = {"allocation_event_count": len(events), "consumption_report_count": len(reports)}
    if not events or not reports:
        return unknown_metric(
            "allocation leases and consumption reports are not both present; "
            "allocation calibration is not measurable yet",
            facts,
        )
    failures = 0
    avoided = 0
    calibration_errors = []
    for report in reports:
        if not isinstance(report, dict):
            continue
        if report.get("exhausted_before_completion") is True:
            failures += 1
        if report.get("allocation_failure_avoided") is True:
            avoided += 1
        predicted = report.get("predicted_consumption")
        actual = report.get("actual_consumption")
        if isinstance(predicted, (int, float)) and predicted > 0 and isinstance(actual, (int, float)):
            calibration_errors.append(abs(actual - predicted) / predicted)
    return {
        "status": "measured",
        "value_kind": "derived",
        "value": {
            "allocation_failure_rate": failures / len(reports),
            "allocation_failures_avoided_rate": avoided / len(reports),
            "mean_consumption_calibration_error": (
                sum(calibration_errors) / len(calibration_errors) if calibration_errors else None
            ),
        },
        "reports": len(reports),
        "failures": failures,
        "failures_avoided": avoided,
        "input_facts": facts,
    }


def compute_metrics(replay, *, deep_validate_observations=True):
    validated = validate_replay(replay, deep_validate_observations=deep_validate_observations)
    observations = validated["observations"]
    decision_events = validated["decision_events"]
    forecast_evaluations = validated["forecast_evaluations"]
    allocation_events = validated["allocation_events"]
    consumption_reports = validated["consumption_reports"]
    return {
        "schema_version": METRICS_SCHEMA,
        "generated_at": replay["generated_at"],
        "facts": {
            "observation_count": len(observations),
            "decision_event_count": len(decision_events),
            "forecast_evaluation_count": len(forecast_evaluations),
            "allocation_event_count": len(allocation_events),
            "consumption_report_count": len(consumption_reports),
        },
        "metrics": {
            "forecast_accuracy": forecast_accuracy(forecast_evaluations),
            "decision_freshness": decision_freshness(decision_events),
            "reset_window_utilization": reset_window_utilization(observations, validated["generated_at"]),
            "allocation_calibration": allocation_metrics(allocation_events, consumption_reports),
        },
    }


def _forecast_window_key(observation):
    signal = observation.get("signal") or {}
    window = signal.get("window") or {}
    facts = signal.get("facts") or {}
    key = (signal.get("unit"), window.get("kind"), window.get("duration"))
    label = facts.get("label") if signal.get("type") in {"cost_budget", "quota_forecast"} else None
    return (*key, label) if label is not None else key


def _is_exhaustion_evidence(observation, window_key):
    """Whether an observation records seat exhaustion matching a forecast window."""
    signal = observation.get("signal") or {}
    signal_type = signal.get("type")
    if signal_type in METERED_SIGNAL_TYPES:
        normalized = metered_view(observation)
        if normalized is None or _forecast_window_key(normalized) != window_key:
            return False
    elif signal_type not in {"seat_state", "failure_observation"}:
        return False
    try:
        return observation_state(observation)[0] == "exhausted"
    except (KeyError, ValueError):
        return False


def evaluate_forecasts(observations, generated_at, tolerance_seconds=FORECAST_EVALUATION_TOLERANCE_SECONDS):
    """Pair journaled quota_forecast predictions with observed exhaustion outcomes.

    Each journaled `quota_forecast` observation carrying a projected_exhaustion_at
    becomes one evaluation: `observed` when a later capacity observation for the
    same seat+window derives `exhausted` (observed_at = that observation's time;
    accuracy is judged by forecast_accuracy against tolerance_seconds),
    `false_alarm` when the predicted moment plus tolerance has passed with no
    exhaustion evidence, `censored` while the outcome is still unknowable.
    """
    ordered = sorted(observations, key=lambda item: item.get("observed_at") or "")
    capacity = [item for item in ordered if (item.get("signal") or {}).get("type") in CAPACITY_SIGNAL_TYPES]
    # Index capacity observations by seat identity once: pairing then scans only
    # same-seat candidates instead of nesting every forecast over every capacity
    # observation (O(F x C), which dominated metrics latency on large journals).
    capacity_by_key = defaultdict(list)
    for candidate in capacity:
        identity = candidate.get("identity") or {}
        capacity_by_key[(identity.get("provider"), identity.get("account"), identity.get("seat"))].append(candidate)
    evaluations = []
    for forecast in ordered:
        if (forecast.get("signal") or {}).get("type") != "quota_forecast":
            continue
        facts = (forecast.get("signal") or {}).get("facts") or {}
        predicted_at = facts.get("projected_exhaustion_at")
        if facts.get("status") != "ok" or not predicted_at:
            continue
        emitted_at = forecast.get("observed_at") or ""
        identity = forecast.get("identity") or {}
        key = (identity.get("provider"), identity.get("account"), identity.get("seat"))
        window_key = _forecast_window_key(forecast)
        observed_at = None
        for candidate in capacity_by_key.get(key, ()):
            if (candidate.get("observed_at") or "") <= emitted_at:
                continue
            if _is_exhaustion_evidence(candidate, window_key):
                observed_at = candidate["observed_at"]
                break
        confidence = facts.get("confidence")
        evaluation = {
            "identity": {"provider": key[0], "account": key[1], "seat": key[2]},
            "confidence": confidence if confidence in CONFIDENCE_LEVELS else "low",
            "target": "exhaustion",
            "predicted_at": predicted_at,
            "tolerance_seconds": tolerance_seconds,
        }
        if observed_at is not None:
            evaluation["outcome"] = "observed"
            evaluation["observed_at"] = observed_at
        elif parse_time(generated_at, "generated_at") > parse_time(
            predicted_at, "facts.projected_exhaustion_at"
        ) + timedelta(seconds=tolerance_seconds):
            evaluation["outcome"] = "false_alarm"
        else:
            evaluation["outcome"] = "censored"
        evaluations.append(evaluation)
    return evaluations


def replay_from_journal(store, generated_at):
    """Build the metrics replay document from a live store.

    All four event streams come from the store: the append-only observation
    journal (including quota_forecast predictions, which evaluate_forecasts
    pairs against later capacity evidence), the decision_events table written
    by the HTTP service for each served decision, and the allocations +
    consumption-report tables. generated_at accepts str or datetime.
    """
    if not isinstance(generated_at, str):
        generated_at = generated_at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    observations = [entry["observation"] for entry in store.journal()]
    return {
        "schema_version": REPLAY_SCHEMA,
        "generated_at": generated_at,
        "observations": observations,
        "decision_events": store.decision_events(),
        "forecast_evaluations": evaluate_forecasts(observations, generated_at),
        "allocation_events": store.list_allocations(),
        "consumption_reports": store.list_consumption_reports(),
    }
