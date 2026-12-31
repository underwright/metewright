# Deterministic preflight (gh-201)

`POST /v1/preflight` answers whether a typed demand can start now on authorized
candidates. It is a deterministic feasibility snapshot, not an allocation: it
never issues a lease, never uses an LLM for a numeric decision, and never
converts missing evidence into capacity.

`POST /v1/pick` remains the older advisory ranking/write-lease surface. The
preflight evaluator deliberately shares the same capability exclusions,
freshness rules, canonical pool resolution, allocation ledger, source-trust
matrix, and capacity-class evidence helpers; pick responses and behavior are
unchanged.

## Request

```json
{
  "schema_version": "metewright.preflight-request.v1",
  "mode": "strict",
  "demand": { "schema_version": "metewright.demand.v1" },
  "candidates": [
    {"provider": "claude", "account": "work", "seat": "primary"}
  ],
  "constraints": {"providers": ["claude"]},
  "policy": {
    "safety_margins": [{"unit": "requests", "amount": 5}]
  }
}
```

- `mode` defaults to `strict`. Strict mode requires matrix-covered
  strict-capable probe evidence for provider-capacity facts, scoped to the
  capacity class being evaluated. Advisory mode may display lower-authority
  evidence for a human, but stale/missing evidence and unknown resource scope
  still cannot become `AVAILABLE`.
- `candidates` is optional. When present, each identity is a legacy seat binding
  (`provider`, optional `account`, `seat`) already authorized in local config or
  the seat registry. When omitted, every registered/configured seat is evaluated.
- The demand itself remains provider-neutral. `requirements.effort` is the v1
  shorthand for one subscription-window or budget bound. The additive
  `requirements.capacity` object carries one upper bound per applicable class:
  - `subscription`: `requests` / `credits` / `tokens`;
  - `rate`: `requests` / `tokens`;
  - `budget`: `usd`;
  - `concurrency.sessions` (defaults to one session because every dispatched attempt
    consumes one coordinated execution slot; declare `capabilities.max_concurrency`
    or provide fresh concurrency evidence for a strict AVAILABLE answer);
  - `local_compute.min_vram_bytes` / `min_mem_bytes`.
- If `effort` and its canonical `capacity` counterpart are both present they
  must agree exactly; conflicting duplicates are invalid.
- `policy.safety_margins` subtracts operator-chosen margin from matching-unit
  headroom. The default margin is zero.

CLI equivalent:

```bash
metewright preflight --demand demand.json --mode strict --json
MW_READ_TOKEN="$MW_READ_TOKEN" metewright preflight --demand demand.json \
  --candidates candidates.json --policy policy.json \
  --base-url http://127.0.0.1:8780 --json
```

Without `--base-url`, the CLI evaluates the same local store directly. With
`--base-url`, it uses the HTTP endpoint, so a consumer can prove parity. Prefer
the `MW_READ_TOKEN` environment variable over `--token` so the bearer credential
is not exposed in the process argument list.

## Evaluation

For each candidate the evaluator:

1. resolves the legacy seat binding onto the canonical portfolio pool using the
   ADR 0005 resolver;
2. returns `DISABLED` for operator-disabled seats, even when quota evidence is
   fresh;
3. returns `INELIGIBLE` for authorization/capability/policy boundaries such as
   insufficient model tier, missing feature, topology mismatch, or an
   unregistered candidate;
4. evaluates every applicable capacity class in the demand;
5. ranks only `AVAILABLE` candidates. Unknowns are listed after known-feasible
   candidates and never receive a numeric advantage.

Subscription, budget, and matching-unit rate-window headroom is conservative:

```text
headroom = max(0, observed_remaining - active_coordinated_reservations - safety_margin)
```

Consumption reported at or before the provider reading's `observed_at` is
treated as already reflected in that reading and is not subtracted again;
unconsumed lease commitment remains subtracted. This avoids the obvious double
count without pretending to know hidden provider accounting. A lease with no
compatible quantified cost makes the matching constraint `UNKNOWN`, not free.
Overlapping windows are separate constraints: the demand must fit every fresh,
unit-compatible window in the same canonical pool. Distinct pools are never
summed.

Strict source trust is part of evidence validation. Matrix `strict-capable`
probe evidence may authorize a strict numeric decision. Manual, foreign,
unregistered, advisory-only, display-only, stale, missing, incomplete, or
conflicting evidence cannot. Lease-derived concurrency is Metewright's own
allocation-ledger state and may be used in strict mode as coordinated state,
not as provider quota evidence.

## Response

Responses are `metewright.preflight.v1` documents:

- `decision_id` — deterministic hash of the demand identity/requirements,
  mode, policy version, candidate outcomes, resource references, evidence refs,
  and numeric constraint facts. Evaluation timestamps are excluded, so the same
  fixture through HTTP and CLI has the same id.
- `policy_version` — currently `preflight-policy-v1`.
- top-level `outcome` — best aggregate outcome;
- `candidates[]` — per-candidate `outcome`, `dispatch_allowed`, reason codes,
  constraints, resource refs, evidence refs, freshness, and rank only when
  `AVAILABLE`.

Outcomes:

| Outcome | Meaning |
| --- | --- |
| `AVAILABLE` | every required constraint is confirmed and headroom fits the demand |
| `CONSTRAINED` | the candidate has some relevant capacity, but not enough for this demand |
| `WAIT_CAPACITY` | the limiting resource is currently empty/full but evidence names a future reset or lease expiry |
| `UNKNOWN` | evidence is missing, stale, incomplete, untrusted in strict mode, unquantified, or unknown-scope |
| `DISABLED` | operator disabled the seat |
| `INELIGIBLE` | authorization/capability/policy boundary excludes it |

Machine-readable reason codes include `capacity_evidence_missing`,
`capacity_evidence_stale`,
`collector_evidence_degraded`, `strict_evidence_ineligible`,
`conflicting_capacity_evidence`,
`resource_scope_unknown`, `insufficient_headroom`,
`active_unquantified_lease_reservation`, `rate_headroom_insufficient`,
`concurrency_headroom_insufficient`, `compute_signal_missing_or_stale`,
`seat_disabled`, and the capability exclusion names shared with pick.

## CLI exit codes

| Code | Meaning |
| ---: | --- |
| 0 | at least one candidate is `AVAILABLE` |
| 2 | no candidate is available for constrained/wait/disabled/ineligible reasons |
| 3 | strict mode is blocked by unknown or invalid evidence |
| 4 | invalid demand/request (HTTP 422 or local validation failure) |
| 5 | service transport or server failure when `--base-url` is used |

## Validation

Synthetic end-to-end validation, with positive and negative cases and no live
provider credentials:

```bash
python scripts/validate_preflight.py
```

The validator covers HTTP/CLI parity, deterministic decision ids, strict stale
evidence, disabled seats, out-of-scope units, overlapping windows, unknown
ordering, lease headroom, double-count avoidance, and service-failure exits.
