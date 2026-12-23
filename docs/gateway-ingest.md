# Gateway metrics ingest & FinOps exports

## Gateway signal adapter contract

Metewright ingests **authorized gateway-reported** usage/budget telemetry as
first-class observations. The gateway remains the enforcement authority:
Metewright never promises provider-side enforcement from local accounting and
never derives enforcement decisions from these records.

Adapter: `metewright.gateway.adapt_gateway_record(record)` maps one gateway
export record to a `metewright.observation.v1` envelope (or raises `ValueError`
when the record is unmappable).

### Mapping (gateway export -> observation)

| Gateway record field | Observation field | Notes |
| --- | --- | --- |
| `provider` | `identity.provider` | required |
| `account` | `identity.account` | required (nullable) |
| `seat` | `identity.seat` | required |
| `source` | `provenance.source` | stored as `gateway:<source>`; gateway provenance intact |
| `provenance_kind` | `provenance.kind` | default `official-api` |
| `observed_at` | `observed_at` | ISO-8601; defaults to now |
| `stale_after` | `stale_after` | defaults to observed_at + 15m |
| `kind="budget"` | `signal.type = budget_usage` | metered spend/cap |
| `spent`, `limit`, `currency`, `reset_at` | `signal.facts` / `signal.unit` | `currency` is ISO-4217, upper-cased; unit = lower-case currency; `remaining = max(limit-spent,0)` |
| `kind="rate"` | `signal.type = rate_usage` | rate/window capacity |
| `used`, `limit`, `unit`, `window`, `reset_at` | `signal.facts` / `signal.unit` / `signal.window` | unit must be a known metering unit (no coercion) |

### Safety rules

- Unknown currency or unit is **rejected as unmappable** (`ValueError`), never coerced.
- One record -> one observation. No cross-entitlement aggregation.
- Quota/usage percentages are never summed across entitlements in exports.
- Provenance keeps the gateway origin (`gateway:<source>`).

## FinOps / calendar exports

`metewright.export` derives planning exports from declared `plan.billing`
metadata (not observed spend):

- `renewal_calendar(seats, fmt="json"|"ical")` — renewal (`renews_at`) and
  credit-expiry (`credit_expires_at`) events with dates/currencies. iCal output
  is RFC 5545 parseable.
- `declared_cost_summary(seats, group_by=("currency","cadence","project"))` —
  declared amounts grouped per currency/cadence/project. Currencies are never
  blended; no cross-entitlement percentage sums are emitted.

Both exports are deterministic and contain only declared metadata.
