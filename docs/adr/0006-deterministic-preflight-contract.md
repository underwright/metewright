# ADR 0006: Deterministic typed-demand preflight contract

- Status: Proposed (becomes Accepted when this PR merges)
- Date: 2026-12-31
- Deciders: Metewright maintainers
- Related: #188, #195, #200, #201, paper §5.1, [ADR 0005](0005-canonical-resource-identity-and-pool-resolution.md)

## Context

`POST /v1/pick` ranks seats and can issue a lease, but consumers were left to
infer whether a typed demand actually fits every applicable capacity
constraint. The roadmap requires a deterministic preflight decision: canonical
pool resolution, provenance/freshness validation, all applicable capacity
classes, active coordinated reservations, safety margins, machine-readable
outcomes/reasons, and no LLM in numeric admission. It also requires that
unknown evidence never receive an arbitrary numeric advantage.

The demand contract from #188 intentionally avoided provider-specific fields,
but its v1 `requirements.effort` shorthand carries only one numeric bound. The
preflight use case needs simultaneous upper bounds for subscription windows,
rate ceilings, budget, concurrency, and local compute.

## Decision

1. **Add a read-only preflight surface.** `POST /v1/preflight` and
   `metewright preflight` evaluate a feasibility snapshot. They never issue or
   mutate a lease; allocation remains the separate race-safe write contract.
2. **Use typed outcomes and evidence.** Outcomes are `AVAILABLE`,
   `CONSTRAINED`, `WAIT_CAPACITY`, `UNKNOWN`, `DISABLED`, and `INELIGIBLE`.
   Every candidate carries reason codes, canonical resource references,
   evidence references, and freshness. Responses carry `policy_version` and a
   deterministic `decision_id` derived from stable decision content, excluding
   evaluation timestamps.
3. **Extend demand v1 additively.** `requirements.capacity` may carry one
   upper bound per relevant class. `requirements.effort` remains valid as the
   v1 shorthand for one subscription or budget bound; conflicting duplicate
   bounds are rejected. This is additive within demand schema major v1.
4. **Evaluate constraints conservatively.** A demand fits a metered pool only
   when every fresh applicable overlapping window has
   `max(0, observed_remaining - active_coordinated_reservations - safety_margin)`
   at least the requested bound. Consumption already reflected in the provider
   reading is not subtracted a second time; unquantified reservations make the
   result unknown rather than free. No cross-pool aggregation is allowed.
5. **Strict evidence is explicit.** Strict mode requires strict-capable matrix
   evidence for provider-capacity facts, scoped to the capacity class being
   evaluated. Missing, stale, incomplete, unregistered, advisory-only,
   display-only, conflicting, or unknown-scope
   evidence yields `UNKNOWN`. Advisory mode may present lower-authority facts
   to a human but cannot override freshness, disabled state, authorization, or
   provider restrictions.
6. **Rank feasibility, not mystery.** Only `AVAILABLE` candidates receive
   ranks. Unknown candidates sort after known-feasible candidates and never
   receive a synthetic numeric advantage.
7. **CLI exits are machine-consumable.** 0 means available; 2 means blocked
   for non-unknown feasibility reasons; 3 means strict unknown/invalid
   evidence; 4 means invalid demand/request; 5 means service failure.

## Consequences

- Consumers can make a dispatch/wait/reject decision without reverse-
  engineering pick scores, while pick remains backwards compatible.
- The additive demand schema remains major-version compatible for existing
  consumers, but preflight validators reject out-of-scope units and conflicting
  duplicate bounds.
- Lease accounting is still approximate because providers do not expose exact
  attribution timing. The contract chooses a conservative, documented rule and
  exposes reservation/allocation evidence rather than claiming a guarantee.
- Race-safe reservation issuance, demand estimation from history, and planner
  scenarios remain separate roadmap items (#202/#205); preflight only supplies
  their deterministic decision primitive.
