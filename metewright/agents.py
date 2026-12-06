"""Underwright-facing required-agent status contract.

Underwright launches agents as ``harness@node``. Metewright stores capacity
evidence per ``(provider, account, seat)`` identity. This module maps an explicit
required-agent list onto those identities and reports, per agent, whether fresh
usable capacity evidence exists.

The result is deliberately conservative: missing, stale, conflicting, or
exhausted evidence is never reported as launchable.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from metewright.derive import (
    CAPACITY_SIGNAL_TYPES,
    derive_state,
    format_time,
    latest_capacity_signals,
    observation_state,
    parse_time,
    utc_now,
)

SCHEMA_VERSION = "metewright.agents-status.v1"
CLOCK_SKEW_TOLERANCE_SECONDS = 300
BLOCKING_STATES = {"exhausted", "expired", "disabled"}
STATUS_BY_STATE = {
    "available": "ready",
    "constrained": "constrained",
    "exhausted": "exhausted",
    "expired": "blocked",
    "disabled": "blocked",
    "unknown": "unknown",
}
REQUIRED_ITEM_KEYS = {"agent_id", "node", "harness", "provider", "account", "seat"}
SUMMARY_KEYS = ("ready", "constrained", "exhausted", "blocked", "stale", "unknown", "missing")


def _window_label(signal: dict) -> str:
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    return str(facts.get("limit_kind") or facts.get("model") or window.get("duration") or window.get("kind") or "quota")


def _nonempty_string(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _split_agent_id(agent_id: str) -> tuple[str | None, str | None]:
    if "@" not in agent_id:
        return None, None
    harness, node = agent_id.split("@", 1)
    return (harness or None), (node or None)


def validate_required(document) -> list[str]:
    """Validate a required-agent document and return human-readable errors."""
    errors: list[str] = []
    if isinstance(document, list):
        items = document
    elif isinstance(document, dict):
        allowed = {"schema_version", "required", "agents"}
        unknown = sorted(set(document) - allowed)
        if unknown:
            errors.append("unknown required-list field(s): " + ",".join(unknown))
        items = document.get("required", document.get("agents"))
        if items is None:
            errors.append("required-list must contain a 'required' array")
            items = []
        elif not isinstance(items, list):
            errors.append("required-list 'required' must be an array")
            items = []
    else:
        return ["required-list root must be an object or array"]

    if not items:
        errors.append("required-list must contain at least one agent")

    seen_agent_ids: set[str] = set()
    for index, item in enumerate(items):
        path = f"required[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{path} must be an object")
            continue
        unknown = sorted(set(item) - REQUIRED_ITEM_KEYS)
        if unknown:
            errors.append(f"{path} has unknown field(s): " + ",".join(unknown))
        agent_id = item.get("agent_id")
        harness = item.get("harness")
        node = item.get("node")
        if agent_id is None:
            if not _nonempty_string(harness) or not _nonempty_string(node):
                errors.append(f"{path} requires agent_id or both harness and node")
        elif not _nonempty_string(agent_id):
            errors.append(f"{path}.agent_id must be a non-empty string")
        else:
            if agent_id in seen_agent_ids:
                errors.append(f"{path}.agent_id is duplicated: {agent_id}")
            seen_agent_ids.add(agent_id)
        for field in ("node", "harness", "provider", "account", "seat"):
            if field in item and not _nonempty_string(item[field]):
                errors.append(f"{path}.{field} must be a non-empty string")
        if "harness" not in item and "provider" not in item and _nonempty_string(agent_id):
            derived_harness, _ = _split_agent_id(agent_id)
            if derived_harness is None:
                errors.append(f"{path} requires harness or provider (or an agent_id like harness@node)")
    return errors


def resolve_required(document) -> list[dict]:
    """Resolve required items into canonical agent identities.

    Raises ``ValueError`` listing every validation problem.
    """
    errors = validate_required(document)
    if errors:
        raise ValueError("; ".join(errors))
    items = document if isinstance(document, list) else document.get("required", document.get("agents"))
    resolved = []
    for item in items:
        agent_id = item.get("agent_id")
        harness = item.get("harness")
        node = item.get("node")
        if agent_id:
            derived_harness, derived_node = _split_agent_id(agent_id)
            harness = harness or derived_harness
            node = node or derived_node
        else:
            agent_id = f"{harness}@{node}"
        provider = item.get("provider") or harness
        seat = item.get("seat") or "default"
        account = item.get("account")
        mapping_errors = []
        if not provider:
            mapping_errors.append("missing_identity_provider")
        if not seat:
            mapping_errors.append("missing_identity_seat")
        resolved.append(
            {
                "agent_id": agent_id,
                "node": node,
                "harness": harness,
                "identity": {"provider": provider, "account": account, "seat": seat},
                "mapping_errors": mapping_errors,
            }
        )
    return resolved


def load_required_file(path: str):
    """Load a required-agent document from a JSON file or ``-`` (stdin)."""
    if path == "-":
        raw = Path("/dev/stdin").read_text(encoding="utf-8")
    else:
        raw = Path(path).expanduser().read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"required-file is not valid JSON: {exc}") from exc


def parse_agent_arg(value: str) -> dict:
    """Parse ``AGENT_ID=PROVIDER/SEAT`` or ``AGENT_ID=PROVIDER/ACCOUNT/SEAT``."""
    if "=" not in value:
        raise ValueError(f"--agent must look like AGENT_ID=PROVIDER/SEAT: {value}")
    agent_id, spec = value.split("=", 1)
    if not agent_id.strip():
        raise ValueError(f"--agent is missing an agent id: {value}")
    parts = spec.split("/")
    if len(parts) == 2:
        provider, seat = parts
        account = None
    elif len(parts) == 3:
        provider, account, seat = parts
        account = account or None
    else:
        raise ValueError(f"--agent identity must be PROVIDER/SEAT or PROVIDER/ACCOUNT/SEAT: {value}")
    return {
        "agent_id": agent_id.strip(),
        "provider": provider.strip(),
        "account": account.strip() if isinstance(account, str) and account.strip() else None,
        "seat": seat.strip(),
    }


def _is_fresh(observation: dict, now) -> bool:
    observed_at = parse_time(observation["observed_at"], "observed_at")
    stale_after = parse_time(observation["stale_after"], "stale_after")
    return observed_at - now <= timedelta(seconds=CLOCK_SKEW_TOLERANCE_SECONDS) and now <= stale_after


def _freshness(capacity_observations: list[dict], now) -> dict:
    if not capacity_observations:
        return {
            "fresh": False,
            "stale": True,
            "age_seconds": None,
            "evidence_count": 0,
            "observed_at": None,
            "stale_after": None,
        }
    fresh = [obs for obs in capacity_observations if _is_fresh(obs, now)]
    if fresh:
        latest = max(fresh, key=lambda obs: parse_time(obs["observed_at"], "observed_at"))
        return {
            "fresh": True,
            "stale": False,
            "age_seconds": max(0.0, (now - parse_time(latest["observed_at"], "observed_at")).total_seconds()),
            "evidence_count": len(capacity_observations),
            "observed_at": latest["observed_at"],
            "stale_after": latest["stale_after"],
        }
    latest = max(capacity_observations, key=lambda obs: parse_time(obs["observed_at"], "observed_at"))
    return {
        "fresh": False,
        "stale": True,
        "age_seconds": max(0.0, (now - parse_time(latest["observed_at"], "observed_at")).total_seconds()),
        "evidence_count": len(capacity_observations),
        "observed_at": latest["observed_at"],
        "stale_after": latest["stale_after"],
    }


def _quota_windows(capacity_observations: list[dict], now) -> list[dict]:
    windows = []
    for observation in latest_capacity_signals(capacity_observations):
        signal = observation["signal"]
        if signal["type"] != "quota_usage":
            continue
        facts = signal.get("facts", {})
        used = facts.get("used")
        limit = facts.get("limit")
        remaining = limit - used if isinstance(used, (int, float)) and isinstance(limit, (int, float)) else None
        windows.append(
            {
                "window_label": _window_label(signal),
                "unit": signal.get("unit"),
                "window": signal.get("window"),
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "reset_at": facts.get("reset_at"),
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
                "fresh": _is_fresh(observation, now),
                "provenance": observation["provenance"],
                "facts": facts,
            }
        )
    return windows


def _aggregate_quota(windows: list[dict], now):
    """Aggregate fresh quota windows into one seat-level state.

    Any exhausted window blocks the seat; otherwise constrained wins over
    available. A window whose reset time has already passed no longer blocks.
    """
    fresh = [window for window in windows if window["fresh"]]
    if not fresh:
        return None, None, None
    rank = {"exhausted": 3, "constrained": 2, "available": 1, "unknown": 0}
    best = None
    for window in fresh:
        state, reset_at = observation_state(
            {
                "signal": {
                    "type": "quota_usage",
                    "facts": window["facts"],
                }
            }
        )
        if state in {"exhausted", "constrained"} and reset_at is not None:
            if parse_time(reset_at, "facts.reset_at") <= now:
                state, reset_at = "available", None
        candidate = (rank.get(state, 0), state, reset_at, window)
        if best is None or candidate[0] > best[0]:
            best = candidate
    _, state, reset_at, window = best
    if state == "exhausted" and reset_at is None:
        reset_at = window["facts"].get("reset_at")
    return state, reset_at, window


def _derive(capacity_observations: list[dict], now):
    non_quota = [obs for obs in capacity_observations if obs["signal"]["type"] != "quota_usage"]
    base = (
        derive_state(non_quota, now)
        if non_quota
        else {
            "state": "unknown",
            "reset_at": None,
            "selected": None,
            "conflict": False,
        }
    )
    windows = _quota_windows(capacity_observations, now)
    quota_state, quota_reset, quota_window = _aggregate_quota(windows, now)
    if base["state"] in BLOCKING_STATES:
        return base["state"], base["reset_at"], base["selected"], "failure_or_seat_state", base["conflict"], windows
    if quota_state is not None:
        selected = quota_window
        return quota_state, quota_reset, selected, "quota_window", base["conflict"], windows
    if base["state"] != "unknown":
        return base["state"], base["reset_at"], base["selected"], "failure_or_seat_state", base["conflict"], windows
    return "unknown", None, None, "none", base["conflict"], windows


def _agent_row(store, item: dict, now) -> dict:
    identity = item["identity"]
    row = {
        "agent_id": item["agent_id"],
        "node": item["node"],
        "harness": item["harness"],
        "identity": identity,
        "status": "missing",
        "launchable": False,
        "reasons": [],
        "state_basis": "none",
        "state": None,
        "reset_at": None,
        "freshness": {
            "fresh": False,
            "stale": True,
            "age_seconds": None,
            "evidence_count": 0,
            "observed_at": None,
            "stale_after": None,
        },
        "last_observed_at": None,
        "evidence_count": 0,
        "quota_windows": [],
    }
    if item["mapping_errors"]:
        row["reasons"] = ["missing_identity_mapping", *item["mapping_errors"]]
        return row

    provider, account, seat = identity["provider"], identity["account"], identity["seat"]
    observations = store.observations_for_identity(provider, account, seat)
    capacity_observations = [obs for obs in observations if obs["signal"]["type"] in CAPACITY_SIGNAL_TYPES]
    row["evidence_count"] = len(capacity_observations)
    if capacity_observations:
        row["last_observed_at"] = max(
            (obs["observed_at"] for obs in capacity_observations),
            key=lambda value: parse_time(value, "observed_at"),
        )
    if not capacity_observations:
        row["reasons"] = ["no_observations"]
        return row

    freshness = _freshness(capacity_observations, now)
    state, reset_at, selected, basis, conflict, windows = _derive(capacity_observations, now)
    row["freshness"] = freshness
    row["quota_windows"] = windows
    row["state_basis"] = basis
    row["reset_at"] = reset_at
    row["state"] = {
        "value": state,
        "provenance": selected["provenance"]
        if selected is not None
        else {
            "kind": "inferred",
            "source": "metewright-agents-derivation",
            "detail": "no fresh usable capacity evidence",
        },
        "observed_at": selected["observed_at"] if selected is not None else format_time(now),
        "stale_after": selected["stale_after"] if selected is not None else format_time(now),
    }

    reasons = []
    if conflict:
        reasons.append("conflicting_evidence")
    if not freshness["fresh"]:
        reasons.append("no_fresh_evidence")
    if state in BLOCKING_STATES:
        reasons.append("state_" + state)
    elif state == "constrained":
        reasons.append("state_constrained")
    elif state == "unknown":
        reasons.append("no_usable_capacity_evidence")
    if not windows:
        reasons.append("no_quota_windows")

    launchable = freshness["fresh"] and state in {"available", "constrained"} and not conflict
    if state == "unknown":
        row["status"] = "stale" if not freshness["fresh"] else "unknown"
    else:
        row["status"] = STATUS_BY_STATE[state]
    row["launchable"] = launchable
    row["reasons"] = reasons
    return row


def agents_status_document(store, config, required, now=None) -> dict:
    now = now or utc_now()
    resolved = resolve_required(required)
    agents = [_agent_row(store, item, now) for item in resolved]
    summary = {key: 0 for key in SUMMARY_KEYS}
    for agent in agents:
        if agent["status"] in summary:
            summary[agent["status"]] += 1
    summary["launchable"] = sum(1 for agent in agents if agent["launchable"])
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_time(now),
        "required_count": len(agents),
        "summary": summary,
        "agents": agents,
    }


def print_agents_status(document: dict) -> None:
    print(f"Metewright agent status @ {document['generated_at']}")
    if not document["agents"]:
        print("(no required agents)")
        return
    header = f"{'AGENT':<32} {'STATUS':<12} {'LAUNCH':<8} {'FRESH':<7} {'RESET':<26} {'WINDOWS':<8} REASONS"
    print(header)
    print("-" * len(header))
    for row in document["agents"]:
        reasons = ",".join(row["reasons"]) or "-"
        reset = row["reset_at"] or "-"
        print(
            f"{str(row['agent_id']):<32} {str(row['status']):<12} {str(row['launchable']):<8} "
            f"{str(row['freshness'].get('fresh')):<7} {str(reset):<26} {len(row['quota_windows']):<8} {reasons}"
        )
