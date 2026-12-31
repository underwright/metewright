# Resource-demand and outcome contract (gh-188)

The observation contract describes provider state; this contract describes
the consumer's side of the seam: what an orchestrator *needs* (demand) and
what it *spent* (outcome), in provider-neutral terms, with join keys that
let cost be reconciled to outcomes without Metewright learning task
semantics. It complements [`consumer-integration.md`](consumer-integration.md)
(allocation lifecycle) — a demand is the forward-looking document behind a
pick; an outcome is the reconciliation document behind consumption/fit
reports.

Schemas (identical copies in `schemas/` and `metewright/schemas/`):

- `demand.schema.json` — `metewright.demand.v1`
- `outcome.schema.json` — `metewright.outcome.v1`

Library entry points: `validate_demand`, `validate_outcome`,
`check_join_key_roundtrip` in `metewright/validation.py`. Runnable proof:
`python scripts/validate/demand_contract.py`; contract tests in
`tests/test_demand_contract.py`.

## Demand

A demand names capability — `model_tier`, `min_context_tokens`, `features`,
an effort estimate, latency bounds, data-locality constraints, policy caps —
and never a provider, account, seat, harness, or model. The same document is
therefore expressible against any provider; mapping it to `POST /v1/pick`
is a field-for-field projection (`requirements`, `effort` →
`estimated_cost`, `locality.allowed_nodes` + `policy` → `constraints`,
`reservation` → `lease`).

`requirements.capacity` is an additive v1 extension for deterministic
preflight: one upper bound per applicable capacity class (`subscription`,
`rate`, `budget`, `concurrency.sessions`, and `local_compute`). `effort`
remains the shorthand for one subscription or budget bound; when both forms
are present they must agree. The exact evaluation semantics, outcomes, and CLI
exit codes are in [`preflight.md`](preflight.md).

- `labels.workload` / `labels.stage` are opaque. Metewright never
  interprets them; they exist so consumers can slice reconciliation.
- `join_keys` (`work_id`, `attempt_id`, `artifact_id`, `evaluation_id`) are
  consumer identifiers. The allocation id joins at lease time.
- `reservation` mirrors allocation-lease fencing (`consumer`,
  `issued_at`, `idempotency_key`, `ttl_seconds`). Reservations stay
  advisory against the provider — never a quota guarantee.

## Outcome

An outcome reports facts against an allocation: `terminal_state`
(completed/failed/cancelled/expired — a lifecycle fact, not a quality
assessment) and metered `actual_usage`. It must echo the demand's
`join_keys` unchanged; `check_join_key_roundtrip` enforces that. Quality
judgments (`quality`, `score`, `rating`, `grade`, `verdict`, `judgment`,
`fit`, `rank`) are consumer-side by design and are rejected by name
(`quality_field_rejected`) at any depth.

## Versioning / deprecation

`schema_version` is `metewright.<kind>.v<major>`. Consumers pin the major
they speak. Additive fields arrive in later minors of the same major; a
document at an unsupported major is refused with the named error
`unsupported_schema_major` (distinct from generic schema errors) so clients
can tell "upgrade" apart from "malformed". A new major means a new schema
file; validators accept exactly the majors they declare.

## Integration modes

Examples in `examples/demand/`, all exercised by the contract tests:

| Mode | Example | Flow |
| --- | --- | --- |
| evidence-only | `evidence-only.demand.json` | Consumer reads quotas/forecast and plans locally; demand is a planning document, no reservation, no outcome required. |
| quote-before-dispatch | `quote-before-dispatch.demand.json` | Demand → advisory pick (no lease) → dispatch decision. |
| reserve/reconcile | `reserve-reconcile.demand.json` + `.outcome.json` | Demand with reservation → lease (allocation id) → work → outcome with actual usage and echoed join keys. |
| local library | `local-library.demand.json` + `.outcome.json` | Consumer validates demand/outcome in-process via `metewright.validation`, no HTTP. |
