"""Forecast calibration: backtest burn-rate predictions against recorded windows.

gh-190. The calibration artifact is a versioned, content-free accuracy
record: mean absolute percentage error and bias of predicted
time-to-exhaustion, grouped by horizon and provider, pinned to the forecast
model version that produced the predictions. Consumers use it to decide how
much to trust a forecast; below the configured quality floor a prediction is
flagged advisory-only instead of being silently trusted.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from metewright.predict import MODEL, analyze_burn_rate, format_time, parse_time
from metewright.validation import QUALITY_FIELDS

CALIBRATION_SCHEMA_VERSION = "metewright.calibration.v1"
DEFAULT_FLOOR_MAPE = 0.35
HORIZONS = ("next_reset", "h24", "window")
# Calibration records carry accuracy facts only. Content-bearing consumer
# fields must never enter the artifact (same never-accept list shape as the
# outcome contract's quality fields, gh-188).
CONTENT_FIELDS = frozenset({"prompt", "content", "transcript", "code", "output", "completion", "messages"})
_ALLOWED_ARTIFACT_KEYS = frozenset(
    {
        "schema_version",
        "model",
        "generated_at",
        "source",
        "kind",
        "observations",
        "floor_mape",
        "horizons",
        "providers",
        "labels",
        "n",
        "mape",
        "bias",
        "censored",
    }
)


def _identity_key(observation):
    identity = observation.get("identity") or {}
    return (identity.get("provider"), identity.get("account"), identity.get("seat"))


def _quota_points(observations):
    """(observed_at, used, limit, reset_at) from one identity's quota observations."""
    points = []
    for observation in observations:
        signal = observation.get("signal") or {}
        if signal.get("type") not in ("quota_usage", "credit_balance", "cost_budget"):
            continue
        facts = signal.get("facts") or {}
        used, limit = facts.get("used"), facts.get("limit")
        if not isinstance(used, (int, float)) or not isinstance(limit, (int, float)):
            if isinstance(facts.get("used_ratio"), (int, float)) and limit:
                used = facts["used_ratio"] * limit
            else:
                continue
        points.append(
            {
                "at": parse_time(observation["observed_at"]),
                "used": used,
                "limit": limit,
                "reset_at": facts.get("reset_at"),
                "observation": observation,
            }
        )
    return sorted(points, key=lambda point: point["at"])


def _horizon(at, predicted_at, reset_at):
    if reset_at is not None and predicted_at <= parse_time(reset_at):
        return "next_reset"
    if predicted_at - at <= timedelta(hours=24):
        return "h24"
    return "window"


def _summarize(samples):
    """samples: list of (ape, signed_relative_error)."""
    if not samples:
        return {"n": 0, "mape": None, "bias": None}
    mape = sum(ape for ape, _signed in samples) / len(samples)
    bias = sum(signed for _ape, signed in samples) / len(samples)
    return {"n": len(samples), "mape": round(mape, 6), "bias": round(bias, 6)}


def backtest(observations, now, model=analyze_burn_rate, min_warmup_points=3, floor_mape=DEFAULT_FLOOR_MAPE):
    """Replay recorded quota windows and score predicted exhaustion times.

    Deterministic for a fixed input: identities, points, and groups are
    visited in sorted order and aggregates are rounded, so the same journal
    slice reproduces the same artifact (generated_at aside).
    """
    by_identity: dict[tuple, list] = {}
    for observation in observations:
        by_identity.setdefault(_identity_key(observation), []).append(observation)

    overall: list = []
    by_horizon: dict[str, list] = {name: [] for name in HORIZONS}
    by_provider: dict[str, list] = {}
    by_label: dict[str, list] = {}
    censored = 0

    for key in sorted(by_identity, key=lambda item: tuple(str(part) for part in item)):
        identity_observations = sorted(by_identity[key], key=lambda obs: obs["observed_at"])
        points = _quota_points(identity_observations)
        provider = key[0] or "unknown"
        for index in range(min_warmup_points, len(points)):
            point = points[index]
            at = point["at"]
            prefix = [obs for obs in identity_observations if parse_time(obs["observed_at"]) <= at]
            analysis = model(prefix, at)
            prediction = analysis.get("prediction") if isinstance(analysis, dict) else None
            if not prediction or not prediction.get("exhausted_at"):
                continue
            predicted_at = parse_time(prediction["exhausted_at"])
            reset_at = point["reset_at"]
            actual_at = None
            for later in points[index + 1 :]:
                if later["used"] >= later["limit"]:
                    actual_at = later["at"]
                    break
            if actual_at is None or (reset_at is not None and actual_at > parse_time(reset_at)):
                censored += 1
                continue
            actual_tte = (actual_at - at).total_seconds()
            predicted_tte = (predicted_at - at).total_seconds()
            if actual_tte <= 0:
                continue
            sample = (abs(predicted_tte - actual_tte) / actual_tte, (predicted_tte - actual_tte) / actual_tte)
            overall.append(sample)
            by_horizon[_horizon(at, predicted_at, reset_at)].append(sample)
            by_provider.setdefault(provider, []).append(sample)
            facts = point["observation"]["signal"].get("facts") or {}
            for label_key in ("workload", "stage"):
                label = facts.get(label_key)
                if isinstance(label, str) and label:
                    by_label.setdefault(f"{label_key}:{label}", []).append(sample)

    return {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "model": MODEL,
        "generated_at": format_time(now),
        "source": {"kind": "recorded-windows", "observations": len(observations)},
        "floor_mape": floor_mape,
        "horizons": {name: _summarize(by_horizon[name]) for name in HORIZONS},
        "providers": {name: _summarize(by_provider[name]) for name in sorted(by_provider)},
        "labels": {name: _summarize(by_label[name]) for name in sorted(by_label)},
        "n": len(overall),
        "mape": _summarize(overall)["mape"],
        "bias": _summarize(overall)["bias"],
        "censored": censored,
    }


def _forbidden_keys(document, path=""):
    found = []
    if isinstance(document, dict):
        for key, value in document.items():
            key_path = f"{path}/{key}" if path else str(key)
            lowered = str(key).lower()
            if lowered in CONTENT_FIELDS or lowered in QUALITY_FIELDS:
                found.append(key_path)
            found.extend(_forbidden_keys(value, key_path))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            found.extend(_forbidden_keys(value, f"{path}/{index}"))
    return found


def validate_calibration_artifact(document) -> list[str]:
    """Schema-check a calibration artifact (lightweight, no jsonschema dep cycle)."""
    messages = [f"content_field_rejected: {path}" for path in _forbidden_keys(document)]
    if not isinstance(document, dict):
        return messages + ["<root>: calibration artifact must be an object"]
    for key in document:
        if key not in _ALLOWED_ARTIFACT_KEYS:
            messages.append(f"{key}: unknown calibration field")
    if document.get("schema_version") != CALIBRATION_SCHEMA_VERSION:
        messages.append(f"schema_version: must be {CALIBRATION_SCHEMA_VERSION!r}")
    if not isinstance(document.get("model"), str) or not document.get("model"):
        messages.append("model: versioned model identifier is required")
    for section in ("horizons", "providers", "labels"):
        entries = document.get(section)
        if entries is None:
            continue
        if not isinstance(entries, dict):
            messages.append(f"{section}: must be an object")
            continue
        for name, summary in entries.items():
            if not isinstance(summary, dict) or set(summary) - {"n", "mape", "bias"}:
                messages.append(f"{section}/{name}: summary must carry only n/mape/bias")
    return messages


def load_calibration_artifact(path):
    """Load + validate an artifact file; (artifact, errors). Missing file -> (None, [])."""
    if not path:
        return None, []
    artifact_path = Path(path)
    if not artifact_path.exists():
        return None, []
    try:
        document = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"calibration artifact unreadable: {exc}"]
    errors = validate_calibration_artifact(document)
    return (None, errors) if errors else (document, [])


def calibration_status(artifact, provider, floor_mape=DEFAULT_FLOOR_MAPE):
    """Quality-floor verdict for one provider under the current model version."""
    if artifact is None:
        return {"status": "unavailable", "advisory_only": True, "mape": None, "model": MODEL}
    if artifact.get("model") != MODEL:
        return {"status": "stale_model", "advisory_only": True, "mape": None, "model": artifact.get("model")}
    summary = (artifact.get("providers") or {}).get(provider)
    if summary is None or summary.get("mape") is None:
        return {"status": "no_samples", "advisory_only": True, "mape": None, "model": MODEL}
    degraded = summary["mape"] > floor_mape
    return {
        "status": "below_floor" if degraded else "calibrated",
        "advisory_only": degraded,
        "mape": summary["mape"],
        "model": MODEL,
        "floor_mape": floor_mape,
        "n": summary.get("n"),
    }
