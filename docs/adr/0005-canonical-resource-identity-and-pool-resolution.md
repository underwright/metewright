# ADR 0005: Canonical resource identity and shared-pool resolution

- Status: Proposed (becomes Accepted when this PR merges)
- Date: 2026-12-30
- Deciders: Metewright maintainers
- Related: #194, #195, #200, paper §§4.2–4.3, [ADR 0004](0004-portfolio-registry-identity-and-consent.md)

## Context

The observation journal is keyed by the operator-visible triple
`(provider, account, seat)`. That triple is a useful legacy seat label, but it
is not a canonical resource identity: one provider entitlement can be observed
through several harnesses or nodes, a local seat label can be an alias rather
than a distinct subscription, and several entitlements can intentionally share
one provider-authorized pool. Treating every harness/host binding as new
capacity double-counts it; guessing that similar labels are the same capacity
can merge distinct entitlements. Strict admission needs a conservative machine
contract instead.

The portfolio registry added in ADR 0004 already owns tenant, entitlement,
pool, collector, and sharing-policy records. This ADR defines how observed
evidence is mapped onto those records without making harness or host part of
the resource key.

## Decision

1. **Resource keys are opaque and stable.** A resolved capacity pool is
   identified by `resource_key = stable_id("respool", tenant_id, pool_id)`;
   entitlement identity similarly uses `stable_id("resent", tenant_id,
   entitlement_id)`. Raw provider/account/seat labels are never resource keys.
2. **Harness and host are observation dimensions only.** `identity.observer`
   topology can help disambiguate registered collectors, but a new harness,
   device, or node never creates a new pool.
3. **Observations may carry explicit resource hints.** `identity.resource` is
   optional and additive. When present it may name `tenant_id`,
   `entitlement_id`, `pool_id`, and `scope`. Explicit hints are required when
   multiple same-provider/account entitlements must remain distinct.
4. **Resolution is conservative and deterministic:**
   - explicit entitlement/pool hints win, but contradicting provider/account
     facts are a conflict;
   - otherwise an exact provider/account/seat match wins when it identifies
     exactly one active entitlement;
   - otherwise a provider/account match may identify exactly one entitlement,
     which permits local seat-label aliases;
   - if multiple candidates remain, a registered active collector matching the
     observer node/harness/probe may disambiguate exactly one candidate;
   - zero matches are unresolved and multiple matches are ambiguous. Both are
     unknown-scope for strict consumers.
5. **Pool selection is evidence-backed.** An explicit pool hint must exist on
   the resolved entitlement. Without a hint, exactly one mapped pool (or
   exactly one account-scope pool) is selected. Multiple possible pools are
   ambiguous rather than guess-merged.
6. **Status exposes canonical pool derivations additively.** The existing seat
   rows remain for backwards compatibility. `resource_pools` groups all journal
   rows that resolve to the same pool and derives one snapshot per group. Rows
   with unresolved, ambiguous, or conflicting identity are never merged into a
   resolved pool; their pool state is forced to `unknown` and carries a
   machine-readable resolution reason, even if the raw meter reading looked
   affirmative.
7. **Capacity is counted per window, never summed across pools.** Within one
   pool, overlapping windows remain separate constraints and the freshest
   same-scope reading wins; when timestamps tie, higher provenance precedence
   wins. Distinct pools retain independent ratios. Status must not expose an
   aggregate percentage that adds or averages unrelated pools.

## Consequences

- Existing single-user seats remain compatible because ADR 0004 migration
  creates deterministic implicit entitlement/pool records.
- Operators who intentionally use multiple local aliases for one entitlement
  can make the mapping explicit with `identity.resource`; without evidence the
  resolver refuses to guess.
- Strict consumers can use `resource_pools[].strict_scope` and distinguish
  unknown-scope from exhausted capacity.
- This slice does not implement preflight/reservation admission or provider-
  specific identity discovery. Those consumers build on the canonical surface
  in #201/#202.
