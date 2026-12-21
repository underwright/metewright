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
view of the whole lifecycle.

## Roles and boundary

```text
Metewright records:  allocation_id → seat, harness, estimated cost, actual consumption,
                     coarse outcome status (foreign provenance)
Consumer records:    allocation_id → task, quality signals, scores, judgments
Join:                value = consumer quality / Metewright consumption
```

Metewright journals *whether* allocated work finished (so consumption can be
calibrated against it). It does not store quality scores, prompts, or
judgments — such fields are rejected (422), not silently dropped.

## Auth

All four calls take `Authorization: Bearer <token>`. `POST /v1/pick` **with a
`lease`**, consumption reports and release are writes and need the write token
(`service.auth.write_env`); a read token gets 403, no token 401. `GET
/v1/allocations/{allocation_id}` needs read (or write). With no tokens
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
  on `candidates[0].allocation_id`.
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

### 3. Report consumption and outcome — `POST /v1/allocations/{allocation_id}/consumption`

```json
{
  "unit": "requests",
  "amount": 11,
  "reporter": "omnigent",
  "outcome": {"status": "succeeded", "detail": "task completed"}
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `unit`, `amount` | yes | Incremental consumption; `amount ≥ 0`, finite. Zero is valid calibration evidence (a failed run that burned nothing). |
| `reported_at` | no | RFC 3339; defaults to server time. |
| `reporter` | with `outcome` | Non-secret consumer identity, `^[A-Za-z0-9][A-Za-z0-9._@:/-]{0,127}$`. |
| `outcome.status` | with `outcome` | `succeeded` \| `failed` \| `partial` \| `abandoned`. |
| `outcome.detail` | no | ≤ 512 chars, sanitized, no secrets. Any other `outcome` field (e.g. `quality`) → 422. |

Report as many times as you like (incremental), before or after release or
expiry — late attribution is accepted. Responses: `201 {report_id,
allocation_id, accepted: true}`; `404 allocation_not_found` for an id
Metewright never leased (foreign/unleased ids are rejected, not created);
`422 invalid_consumption_report` with `details[]` for bad input.

### 4. Release — `POST /v1/allocations/{allocation_id}/release`

Releases the reservation as soon as the work has started or finished.
Idempotent: a repeat returns `duplicate: true`. Unknown id → 404.

### 5. Read back — `GET /v1/allocations/{allocation_id}`

```json
{
  "schema_version": "metewright.allocation.v1",
  "lease": {"allocation_id": "alloc-…", "identity": {…}, "harness": "omnigent-runner",
            "estimated_cost": {…}, "status": "released", "issued_at": "…", "expires_at": "…"},
  "consumption": {
    "reports": [{"report_id": "report-…", "allocation_id": "alloc-…", "unit": "requests",
                 "amount": 11, "reporter": "omnigent", "outcome": {"status": "succeeded"}, "reported_at": "…"}],
    "totals": [{"unit": "requests", "amount": 11}]
  },
  "outcomes": [{"report_id": "report-…", "reported_at": "…", "status": "succeeded",
                "provenance": {"kind": "foreign", "source": "omnigent"}}]
}
```

`outcomes[]` is the consumer's claim, labeled `provenance.kind: "foreign"`
with the reporter as `source`; `consumption` holds the measured facts.

## Reference client

[`examples/consumers/neutral_consumer.py`](../examples/consumers/neutral_consumer.py)
is a stdlib-only client implementing exactly these calls; a `with
client.lease(...)` block releases on exit. Vendor it or reimplement it — it
imports nothing from Metewright.

## Validation

```bash
python scripts/validate_second_consumer.py               # spawns a local serve with write auth
MW_CONSUMER_TOKEN=… python scripts/validate_second_consumer.py --base-url http://127.0.0.1:8780   # live serve
```

Positive: a scripted consumer (reporter `omnigent`) completes pick → lease →
consumption + outcome → release; `GET /v1/allocations/{id}` shows the
attributed reports, totals, and the foreign-provenance outcome; the client
uses only OpenAPI-documented endpoints. Negative: an unleased/foreign
`allocation_id` is rejected 404; unattributed outcomes, quality-score fields,
unknown statuses, and negative amounts are rejected 422; a consumer without
the write token cannot take a lease (401); the rejected reports don't change
the allocation. Live mode leaves one released allocation in the target
journal.
