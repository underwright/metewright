# Allocation leases and the allocation-ID join contract

Metewright allocations are short-lived capacity reservations, not execution guarantees. A lease prevents parallel workers from independently spending the same remaining quota while an orchestrator starts work.

## Issuing a lease

`POST /v1/pick` remains advisory when it only ranks candidates. Supplying `lease` makes it a write operation that attempts to reserve the best eligible candidate atomically:

```json
{
  "requirements": {"model_tier": "heavy"},
  "estimated_cost": {"unit": "requests", "amount": 30},
  "lease": {"ttl_seconds": 300, "harness": "claude-code"}
}
```

A successful response contains `lease.allocation_id` and repeats that join key on the candidate that received the lease. Lease fields include seat identity, harness, estimated cost, issue time, expiry, and `status: active`.

Capacity accounting is conservative:

- active quantified leases reserve their estimated amount in the same unit;
- unquantified or unit-incompatible leases make a seat unsafe for additional lease issuance;
- a lease request without an estimated cost is exclusive for that seat because the required reservation cannot be quantified — unless the seat declares `capabilities.max_concurrency`, in which case cost-less leases each take one session slot;
- a seat whose active lease count has reached `capabilities.max_concurrency` refuses new leases inside the issuing transaction (`session ceiling reached`) and is excluded from lease-requested picks with `session_ceiling_reached`; a provider-reported full ceiling (`concurrency` signal, `active >= limit`) is excluded the same way;
- if no candidate can be leased, the response has `lease.status: unavailable` and `allocation_id: null`.

## Expiry and release

Leases expire automatically at `expires_at`; expired leases no longer reserve capacity, so agent death cannot deadlock a seat. `POST /v1/allocations/{allocation_id}/release` explicitly releases an active lease and is idempotent. Consumption reports are still accepted after release or expiry because late attribution is useful calibration evidence.

## Consumption attribution and the ecosystem join

Report actual incremental consumption with:

```http
POST /v1/allocations/{allocation_id}/consumption
```

```json
{"unit": "requests", "amount": 12.5}
```

Zero is valid and important: failed allocations that burned nothing are calibration data. Negative amounts are rejected. `GET /v1/allocations/{allocation_id}` returns the lease plus every consumption report and totals by unit.

The cross-system contract is deliberately narrow:

```text
Metewright records:  allocation_id → seat, harness, estimated cost, actual consumption
Omnigent records:    allocation_id → task outcome, quality signals
Join:                value = outcome / consumption
```

Metewright owns consumption/capacity attribution only. It does not store task quality, outcome scores, prompts, or orchestrator-owned performance judgments.

Validate lease issue, overcommit prevention, expiry, release, zero/positive reporting, negative input handling, and the OpenAPI contract with:

```bash
python scripts/validate_allocation.py
```
