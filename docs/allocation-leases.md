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

## Launch commands (partyline)

Seats can declare a launch command in config: `seats[].partyline = {"command": "kimi-pl", "unrestricted_args": ["--yolo"]}`. Candidates carry it on `candidate.partyline`, and the CLI renders the assembled command for the top pick:

```bash
metewright pick --command                  # -> kimi-pl --yolo (top-ranked candidate)
metewright pick --command --providers kimi # constrain the pick first
metewright pick                            # ranked candidate list with commands
```

`pick --command` exits non-zero when there are no eligible candidates or the picked seat has no `partyline.command` configured. Args are shell-quoted. When nothing qualifies, the failure aggregates the exclusion reasons and the earliest capacity reset so "no capacity" comes with an "until when":

```text
FAIL pick: no eligible candidates (model_tier_below_requirement x3; state_exhausted x1; earliest capacity reset at 2026-12-20T15:40Z)
```

Validate with `python scripts/validate_pick_command.py`.

## Workload classes

`pick` takes the task's demands as `requirements` (`model_tier`, `min_context_tokens`, `features`). On the CLI these map to flags; `--workload` is a named shorthand:

```bash
metewright pick --command --workload design    # design -> model_tier heavy
metewright pick --command --workload validate  # validate -> model_tier light
metewright pick --model-tier medium --features code-review
```

Built-in classes: `design` → heavy, `build`/`review` → medium, `validate` → light. Operators can redefine or add classes under config `workloads` (`{"triage": {"model_tier": "light"}}`); explicit `--model-tier`/`--min-context`/`--features` always override the workload-derived requirement. Tiers are minimums — a `light` requirement still admits heavy seats; seats with no declared `capabilities.model_tier` fail any tier requirement.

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

Metewright owns consumption/capacity attribution only. It does not evaluate task quality, compute outcome scores, or store prompts. Orchestrators may *report* their own fit/outcome judgment back with `POST /v1/allocations/{allocation_id}/fit`; Metewright journals it as foreign-provenance inference (`provenance.source = orchestrator:<id>`) that nudges pick ranking and never overrides declared capability gates — see [`http-api.md`](http-api.md#outcome-refined-capability-fit-foreign-provenance) and `python scripts/validate_capability_fit.py`. The complete orchestrator-neutral consumer lifecycle and reference client are in [`consumer-integration.md`](consumer-integration.md), validated by `python scripts/validate_second_consumer.py`.

Validate lease issue, overcommit prevention, expiry, release, zero/positive reporting, negative input handling, and the OpenAPI contract with:

```bash
python scripts/validate_allocation.py
```
