# Orchestrator-neutral consumer integration (allocation lifecycle)

This is the contract any orchestrator follows to consult Metewright before
choosing a harness/seat and to report back against the resulting
`allocation_id`. Omnigent is the reference second consumer (PRD success
metric "second orchestrator consumer integrated beyond Underwright"); nothing
here depends on an Underwright-specific field, endpoint, or naming
convention (`uw-alloc:*`, `seat_states`, `seat_quota_windows`, and
`metewright ship` are Underwright-side and **not** part of this contract).

Lease mechanics, capacity accounting, and expiry are specified in
[`allocation-leases.md`](allocation-leases.md); this doc is the consumer's
view of the whole lifecycle. The versioned demand/outcome documents behind
this lifecycle (provider-neutral requirements, join keys, reconciliation)
are specified in [`demand-contract.md`](demand-contract.md).

## Roles and boundary

```text
Metewright records:  allocation_id → seat, harness, estimated cost, actual consumption,
                     orchestrator-reported fit/outcome signals (foreign provenance)
Consumer records:    allocation_id → task, quality evidence, scores, judgments
Join:                value = consumer quality / Metewright consumption
```

Metewright owns capacity and consumption attribution. It never evaluates task
quality itself. A consumer may report a coarse outcome/fit signal back against
the `allocation_id`; Metewright journals that claim as foreign-provenance
inference so later picks can rank seats with fresh positive fit slightly
higher. Rich quality evidence, prompts, scores beyond the optional scalar
`fit`, and judgments stay on the consumer side. Unknown report fields are
rejected (422), not silently dropped.

**Degraded mode.** If Metewright is unreachable or its probe plane is down
(`POST /v1/pick` answers 5xx, e.g. `503 probe_plane_unavailable`), fall back to
your own local policy. Do not read that as exhaustion. The local run has no
Metewright identity, so launch it with no `lease.identity` and no
`allocation_id`, and do not report consumption or fit against an invented id.
"Unavailable" is only a claim the consumer may act on when fresh evidence says
no capacity exists. Conformance to this rule is checked by
[`consumer-conformance.md`](consumer-conformance.md).

## Auth

All lifecycle calls take `Authorization: Bearer <token>`. `POST /v1/pick`
**with a `lease`**, consumption reports, fit reports, and release are writes
and need the write token (`service.auth.write_env`); a read token gets 403, no
token 401. `POST /v1/pick` without `lease` and `GET
/v1/allocations/{allocation_id}` need read (or write). With no tokens
configured (loopback default), all are allowed.

## Lifecycle

### 1. Pre-flight pick + lease — `POST /v1/pick`

```json
{
  "requirements": {"model_tier": "heavy", "min_context_tokens": 100000, "features": ["chat"]},
  "constraints": {"nodes": ["node-a"], "exclude_unknown": true},
  "estimated_cost": {"unit": "requests", "amount": 30},
  "lease": {"ttl_seconds": 300, "harness": "omnigent-runner"}
}
```

- `requirements` / `constraints` filter and rank candidates; omit `lease` for a
  read-only advisory ranking.
- With `lease`, the best eligible seat is reserved atomically. Response:
  `lease.status: "active"`, `lease.allocation_id`, `lease.identity`
  (`provider`/`account`/`seat`), `lease.expires_at`. The same id is repeated
  on the candidate that received the lease.
- No capacity → `lease.status: "unavailable"`, `allocation_id: null`, and
  `excluded[].reasons` say why. The consumer routes elsewhere or backs off; it
  must not run on an unleased seat and then report against a made-up id.
- `lease.harness` is the consumer's own free-form harness label.

Keep the `allocation_id` with your task record — it is the only join key.

### 2. Run the work

Launch on `lease.identity`. Renewal is not supported: pick a TTL that covers
startup; once the work has started, the reservation's job is done. Expired
leases free their capacity automatically, so a crashed consumer cannot
deadlock a seat.

### 3. Report measured consumption — `POST /v1/allocations/{allocation_id}/consumption`

```json
{"unit": "requests", "amount": 11}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `unit`, `amount` | yes | Incremental consumption; `amount ≥ 0`, finite. Zero is valid calibration evidence (a failed run that burned nothing). |
| `reported_at` | no | RFC 3339; defaults to server time. |

Consumption is the factual metered side of the boundary. Do not put outcome,
fit, quality, or reporter fields on this call; they are rejected as unknown
fields. Report as many times as you like (incremental), before or after
release or expiry — late attribution is accepted. Responses: `201` with
`{report_id, allocation_id, accepted: true}`; `404 allocation_not_found` for
an id Metewright never leased (foreign/unleased ids are rejected, not
created); `422 invalid_consumption_report` with `details[]` for bad input.

### 4. Report outcome/fit — `POST /v1/allocations/{allocation_id}/fit`

```json
{
  "orchestrator": "omnigent",
  "outcome": "success",
  "task_class": "implementation",
  "model": "claude-sonnet",
  "note": "task completed"
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `orchestrator` | yes | Non-secret consumer identity, 1–128 chars; journaled as `orchestrator:<id>`. |
| `outcome` | yes | `success` \| `partial` \| `failure`. |
| `fit` | no | Optional scalar 0–1; defaults to 1 / 0.5 / 0 from `outcome`. |
| `task_class`, `model`, `note` | no | Coarse classification/context only; no prompts or secrets. |
| `observed_at` | no | RFC 3339; defaults to server time. |
| `ttl_seconds` | no | Freshness horizon, default 7 days, max 90 days. |

The response is `201` with the journaled `capability_signal` observation
metadata. Identical re-posts are idempotent (`200`, `status: "duplicate"`).
Unknown allocations are `404`; malformed reports and unknown fields (for
example `quality`) are `422`. The signal is provenance-tagged: the journal
observation has `provenance.kind: "inferred"` and `provenance.source:
"orchestrator:<id>"`, while aggregated seat/pick inference labels the set of
such signals `provenance.kind: "foreign"`. It nudges ranking only; declared
capabilities remain the hard gate.

### 5. Release — `POST /v1/allocations/{allocation_id}/release`

Releases the reservation as soon as the work has started or finished.
Idempotent: a repeat returns `duplicate: true`. Unknown id → 404.

### 6. Read back — `GET /v1/allocations/{allocation_id}`

```json
{
  "schema_version": "metewright.allocation.v1",
  "lease": {"allocation_id": "alloc-…", "identity": {…}, "harness": "omnigent-runner",
            "estimated_cost": {…}, "status": "released", "issued_at": "…", "expires_at": "…"},
  "consumption": {
    "reports": [{"report_id": "report-…", "allocation_id": "alloc-…", "unit": "requests",
                 "amount": 11, "reported_at": "…"}],
    "totals": [{"unit": "requests", "amount": 11}]
  }
}
```

Consumption reports are visible here. Fit/outcome signals are journal
observations rather than consumption rows; read them back with
`GET /v1/history?signal=capability_signal&seat=<seat>&account=<account>` and
filter `facts.allocation_id`, or inspect the seat's aggregate
`reported_fit` block with `GET /v1/seats/{provider}/{seat}?account=<account>`.

## Reference client

[`examples/consumers/neutral_consumer.py`](../examples/consumers/neutral_consumer.py)
is a stdlib-only client implementing exactly these calls; a `with
client.lease(...)` block releases on exit. Vendor it or reimplement it — it
imports nothing from Metewright.

## Validation

```bash
python scripts/validate_second_consumer.py               # spawns a local serve with write auth
MW_CONSUMER_TOKEN=<write-token> python scripts/validate_second_consumer.py --base-url http://127.0.0.1:8780   # live serve
```

Positive: a scripted consumer (orchestrator `omnigent`) completes pick →
lease → consumption + fit/outcome → release; `GET /v1/allocations/{id}`
shows the attributed consumption reports and totals; the fit signal is
journaled against the allocation with orchestrator/foreign provenance; the
client uses only OpenAPI-documented endpoints. Negative: an unleased/foreign
`allocation_id` is rejected 404 for both consumption and fit; outcome or
quality fields smuggled into consumption are rejected 422; missing
orchestrator, unknown outcome status, invalid fit, and negative amounts are
rejected 422; a consumer without the write token cannot take a lease (401);
rejected reports don't change the allocation or fit journal. Live mode
leaves one released allocation in the target journal.

### Conformance kit (for your own integration)

Consumers outside this repo can run the same seam checks in their own CI:
`python -m metewright.conformance --consumer your_adapter.py:Factory`. The
kit runs ten clauses against an in-process fake Metewright and prints a
per-clause verdict. Clause list, adapter contract, and report format are in
[`consumer-conformance.md`](consumer-conformance.md). Validator:
`python scripts/validate/consumer_conformance.py`.
