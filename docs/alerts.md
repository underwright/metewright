# Seat-state transition alerts

Metewright can emit a signal when a seat's derived `seat_state` transitions.
Alerting is **opt-in**: without an `alerts` block in the config (or a per-seat
`alerts` override) nothing fires and no alerting machinery runs. When enabled,
each collect cycle classifies every new `seat_state` observation against the
last journaled state for that identity and emits one alert per qualifying
transition — evaluated *before* the new observation is ingested, so the
comparison is always against the previously durable state.

## Transition classes

Alert states are `expired`, `exhausted`, `disabled`; recovery targets are
`available` and `constrained` (a seat that is near its limit is usable again —
`constrained` blocks nothing in Underwright's gate).

| from → to | transition emitted |
| --- | --- |
| anything → `expired` / `exhausted` / `disabled` | that state's name |
| `expired`/`exhausted`/`disabled` → `available` | `recovered` |
| `expired`/`exhausted`/`disabled` → `constrained` | `recovered` |
| `available`/`unknown` → `constrained` | none |
| `constrained` → `available` | none |
| same → same, or missing prior state | none |

The `transitions` config list is an allowlist over these class names; the
default is all four: `["expired", "exhausted", "disabled", "recovered"]`.

## Config

Global block, with optional per-seat override (`seat.alerts` keys merge over
the global block):

```json
"alerts": {
  "sinks": ["log", "stdout", "webhook"],
  "webhook": {"url": "https://ops.example/alert", "timeout_seconds": 10},
  "transitions": ["expired", "exhausted", "disabled", "recovered"],
  "cooldown_seconds": 900
}
```

- `sinks` — any of `log`, `stdout`, `webhook`; unknown names are filtered
  out. Default `["log"]`.
- `cooldown_seconds` — default 900. A per-seat marker (`alert_markers` table)
  suppresses repeat alerts landing on the **same** `to_state` inside the
  window. `recovered` bypasses the cooldown — recovery always fires.
- `PUT /v1/config` applies `alerts` immediately (`applied_immediately`), no
  restart needed; file edits take effect on the next collect run.

## Payload (`metewright.alert.v1`)

```json
{
  "schema_version": "metewright.alert.v1",
  "provider": "claude",
  "account": "default",
  "seat": "primary",
  "node": "local",
  "transition": "recovered",
  "from_state": "exhausted",
  "to_state": "constrained",
  "observed_at": "2026-12-17T12:00:00Z",
  "reason": "…"  // free text, redact_text-sanitized, capped at 500 chars
}
```

## Sinks

- **`log`** — `logging` WARNING for alert-state transitions, INFO for
  `recovered`. Lands wherever stderr goes: journald under the systemd units,
  `collector.log` under the cron wrapper.
- **`stdout`** — payloads are surfaced on the collect/monitor result JSON
  (`alerts` key) so stdout stays a single parseable document; nothing prints
  mid-run.
- **`webhook`** — `POST` of the `metewright.alert.v1` JSON to `webhook.url`
  with `timeout_seconds` (default 10). A configured webhook sink with no
  `url` logs an error and counts as a failed delivery.

## Durability: journal + retry

- Every emitted alert is journaled as an `alert_emit` observation (source
  `alert-engine`) recording `transition`, `from_state`/`to_state`, and
  `delivered_sinks`/`failed_sinks` — so the journal is the audit trail, and
  `metewright ship` forwards alerts to the aggregation plane like any other
  observation.
- A failed webhook delivery is persisted to `pending_alerts` and retried on
  each subsequent collect cycle; the row is dropped after 5 attempts
  (`MAX_WEBHOOK_ATTEMPTS`) with an error log.

## Validate

- `python -m pytest tests/test_alerts.py` — classification + config-merge
  unit tests (including `alert-state → constrained` recovery).
- `python scripts/validate_alerts.py` — end-to-end: stub webhook, fixture
  seat transitions, exactly-once delivery, steady-state silence, dead-webhook
  pending + retry, and the `expired → constrained` recovery case.
