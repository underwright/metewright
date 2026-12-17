"""Seat-state transition alerts (gh-69).

Each collect classifies seat_state transitions (available -> expired /
exhausted / disabled, alert-state -> recovered) against the last journaled
state, then emits an alert per configured sink. A transition from an alert
state to either RECOVERY_STATES value (available or constrained — the seat is
usable again, just near limit) is reported as `recovered`. Emitted alerts are
themselves journaled as alert_emit observations for auditability; webhook
failures are persisted and retried on later cycles.
"""

import json
import logging
import urllib.request
from datetime import timedelta

from metewright.derive import format_time, parse_time, utc_now
from metewright.security import redact_text

log = logging.getLogger(__name__)

ALERT_STATES = {"expired", "exhausted", "disabled"}
RECOVERY_STATES = {"available", "constrained"}
DEFAULT_TRANSITIONS = ["expired", "exhausted", "disabled", "recovered"]
KNOWN_SINKS = {"log", "stdout", "webhook"}
MAX_WEBHOOK_ATTEMPTS = 5
WEBHOOK_TIMEOUT_SECONDS = 10


def resolve_alerts(config: dict, seat: dict | None = None) -> dict | None:
    """Merge global `alerts:` config with an optional per-seat override.

    Returns None when alerting is not configured (no `alerts` block and no
    seat override) — alerting is opt-in.
    """
    merged = dict(config.get("alerts") or {})
    if seat:
        merged.update(seat.get("alerts") or {})
    if "alerts" not in config and not (seat and "alerts" in seat):
        return None
    sinks = [s for s in (merged.get("sinks") or ["log"]) if s in KNOWN_SINKS]
    return {
        "sinks": sinks or ["log"],
        "webhook": merged.get("webhook") or {},
        "transitions": merged.get("transitions") or list(DEFAULT_TRANSITIONS),
        "cooldown_seconds": float(merged.get("cooldown_seconds") or 900),
    }


def classify_transition(from_state: str | None, to_state: str | None) -> str | None:
    if not from_state or not to_state or from_state == to_state:
        return None
    if to_state in ALERT_STATES:
        return to_state
    if from_state in ALERT_STATES and to_state in RECOVERY_STATES:
        return "recovered"
    return None


def build_payload(options: dict, transition: str, from_state: str, to_state: str, observed_at: str, reason) -> dict:
    return {
        "schema_version": "metewright.alert.v1",
        "provider": options.get("provider") or "unknown",
        "account": options.get("account"),
        "seat": options.get("seat") or "unknown",
        "node": options.get("node"),
        "transition": transition,
        "from_state": from_state,
        "to_state": to_state,
        "observed_at": observed_at,
        "reason": redact_text(str(reason or ""))[:500],
    }


def alert_key(payload: dict) -> str:
    material = json.dumps(
        {
            "provider": payload["provider"],
            "account": payload["account"],
            "seat": payload["seat"],
            "to_state": payload["to_state"],
            "observed_at": payload["observed_at"],
        },
        sort_keys=True,
    )
    import hashlib

    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _deliver(sink: str, payload: dict, webhook: dict) -> bool:
    if sink == "log":
        message = (
            f"ALERT {payload['provider']}/{payload.get('account') or '-'}/{payload['seat']}: "
            f"{payload['from_state']} -> {payload['to_state']} ({payload['transition']}) {payload['reason']}"
        )
        if payload["transition"] == "recovered":
            log.info(message)
        else:
            log.warning(message)
        return True
    if sink == "stdout":
        # The caller surfaces payloads on the result JSON so stdout stays a
        # single parseable document — nothing prints mid-run.
        return True
    if sink == "webhook":
        url = webhook.get("url")
        if not url:
            log.error("alert webhook sink configured without webhook.url")
            return False
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=webhook.get("timeout_seconds") or WEBHOOK_TIMEOUT_SECONDS):
                return True
        except Exception as exc:
            log.warning("alert webhook POST to %s failed: %s", url, exc)
            return False
    return False


def emit_alerts(store, options: dict, observations: list[dict], alerts: dict, emit_observation) -> list[dict]:
    """Detect transitions on new seat_state observations and fire sinks.

    Must run BEFORE the new observations are ingested so `latest_seat_state`
    reflects the prior state. Returns emitted payloads (the `stdout` sink
    content — callers put these on the result JSON).
    """
    emitted = []
    now = utc_now()
    cooldown = timedelta(seconds=alerts["cooldown_seconds"])
    for observation in observations:
        if observation["signal"].get("type") != "seat_state":
            continue
        identity = observation["identity"]
        previous = store.latest_seat_state(identity["provider"], identity.get("account"), identity["seat"])
        if not previous:
            continue
        prev_state = previous["signal"].get("facts", {}).get("state")
        new_state = observation["signal"].get("facts", {}).get("state")
        transition = classify_transition(prev_state, new_state)
        if not transition or transition not in alerts["transitions"]:
            continue
        marker = store.alert_marker(identity["provider"], identity.get("account"), identity["seat"])
        if marker and transition != "recovered" and marker["to_state"] == new_state:
            last_alerted = parse_time(marker["alerted_at"], "alerted_at")
            if now - last_alerted < cooldown:
                continue
        payload = build_payload(
            options,
            transition,
            prev_state,
            new_state,
            observation["observed_at"],
            observation["signal"].get("facts", {}).get("reason"),
        )
        failed_sinks = [s for s in alerts["sinks"] if not _deliver(s, payload, alerts["webhook"])]
        store.upsert_alert_marker(
            identity["provider"], identity.get("account"), identity["seat"], new_state, format_time(now)
        )
        emit_observation(
            store,
            options,
            {
                "type": "alert_emit",
                "unit": None,
                "window": None,
                "facts": {
                    "transition": transition,
                    "from_state": prev_state,
                    "to_state": new_state,
                    "delivered_sinks": [s for s in alerts["sinks"] if s not in failed_sinks],
                    "failed_sinks": failed_sinks,
                },
            },
            source="alert-engine",
        )
        if failed_sinks:
            store.add_pending_alert(alert_key(payload), payload, failed_sinks)
        emitted.append(payload)
    return emitted


def retry_pending_alerts(store, alerts: dict) -> int:
    """Retry persisted webhook deliveries; returns count still pending."""
    pending = 0
    now = utc_now()
    for row in store.pending_alerts():
        sinks = json.loads(row["sinks"])
        payload = json.loads(row["payload"])
        remaining = [s for s in sinks if not _deliver(s, payload, alerts["webhook"])]
        if not remaining:
            store.delete_pending_alert(row["alert_key"])
            log.info("pending alert %s delivered on retry", row["alert_key"])
            continue
        if row["attempts"] + 1 >= MAX_WEBHOOK_ATTEMPTS:
            store.delete_pending_alert(row["alert_key"])
            log.error("pending alert %s dropped after %d attempts", row["alert_key"], row["attempts"] + 1)
            continue
        store.update_pending_alert(row["alert_key"], remaining, row["attempts"] + 1, format_time(now))
        pending += 1
    return pending
