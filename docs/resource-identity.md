# Canonical resource identity and shared pools

Implemented slice: gh-200. Architecture rationale: [ADR 0005](adr/0005-canonical-resource-identity-and-pool-resolution.md).

Metewright's legacy seat key `(provider, account, seat)` is an operator-facing
binding label. It is not enough to decide whether two observations describe the
same subscription capacity. Canonical resource resolution maps observations to
portfolio entitlements and pools before capacity is used by strict consumers.

The rule is deliberately conservative:

- harness and host are **observer dimensions**, never new pools by themselves;
- explicit evidence may merge aliases into one pool;
- ambiguous or conflicting evidence is **unknown-scope**, never guess-merged;
- distinct entitlements and distinct pool ids remain distinct even when they
  belong to the same provider account/person;
- overlapping quota windows on one resolved pool remain separate constraints;
- status never sums or averages percentages across distinct pools.

## Observation resource hints

`metewright.observation.v1` now accepts optional `identity.resource`:

```json
{
  "provider": "claude",
  "account": "acct-alice",
  "seat": "local-alias",
  "observer": {"node": "node-a", "harness": "devin"},
  "resource": {
    "tenant_id": "factory",
    "entitlement_id": "ent-alice-claude",
    "pool_id": "pool-7f2a",
    "scope": "account"
  }
}
```

All fields are opaque identifiers/labels, not credentials. `tenant_id`,
`entitlement_id`, and `pool_id` use the same portable id character set as the
portfolio registry. The object is optional so existing producers remain valid.
Producers that know the portfolio mapping should emit it whenever multiple
entitlements could share provider/account labels or when local seat labels are
aliases.

## Resolution order

Resolution is a pure function of the observation and active portfolio
entitlement records:

1. An explicit `entitlement_id` selects that entitlement. A matching
   `tenant_id` disambiguates ids across tenants. Provider/account facts that
   contradict the entitlement are a `conflict`. A different local `seat` label
   is permitted as an alias because seat labels are bindings, not canonical
   resources.
2. Without an explicit entitlement, an exact provider/account/seat match wins
   when it identifies exactly one active entitlement.
3. Otherwise a provider/account match may resolve exactly one entitlement,
   which supports local seat-label aliases without assuming that a new harness
   or host is new capacity.
4. If multiple candidates remain, an active collector registration matching
   observer node/harness/probe may disambiguate exactly one candidate.
5. Zero matches are `unresolved`; multiple matches are `ambiguous`.

Pool selection is similarly strict. An explicit pool id must be mapped on the
resolved entitlement. Without one, exactly one mapped pool (or exactly one
`account`-scope pool) is selected. Multiple possible pools are ambiguous.

Revoked entitlements do not resolve. `unresolved`, `ambiguous`, and `conflict`
are different operator diagnostics, but all are `strict_scope: "unknown"`.

## Status surface

`GET /v1/status` remains backwards compatible: the existing `seats` rows are
unchanged legacy seat views. The response additionally contains
`resource_pools`, the canonical surface strict consumers should use. Like the
rest of `/v1/status`, this is the fleet-operator view protected by the existing
read bearer boundary; it is not yet a per-member scoped capacity view. Caller-
scoped resource views can layer on the portfolio visibility rules in a follow-up
without changing the canonical resolution contract. Each row includes:

- opaque `resource_key` / `entitlement_key` when resolved;
- `tenant_id`, `pool_id`, `scope`, entitlement ids, authorized principals,
  model/harness applicability, and permitted execution identities;
- `source_identities` and `observers`, showing which legacy bindings and
  harness/host dimensions contributed evidence;
- `resolution.status` (`resolved`, `unresolved`, `ambiguous`, or `conflict`)
  plus a machine-readable reason;
- one derived `state`, `windows`, `strict_evidence`, and freshness-bearing
  evidence for the merged observation group;
- `capacity_accounting`, documenting `counted_once`,
  `freshest_then_provenance_precedence` same-scope reconciliation, and
  `cross_pool_aggregation: none`.

Rows that resolve to the same pool are derived together exactly once. Within a
pool, the latest reading per window is the capacity fact; if two same-scope
readings share a timestamp, higher provenance precedence wins. A fresher
lower-authority row still wins over an older row because freshness is primary.
This is reconciliation of duplicate measurements, not arithmetic addition of
capacity.

Unknown-scope groups are not merged into resolved pools. Their canonical pool
`state` is forced to `unknown`; `evidence_state` preserves what the raw meter
would have derived for operator debugging. Strict consumers must use
`strict_scope` and `strict_evidence.reason` rather than treating that raw
reading as available or exhausted.

## Operational guidance

- Prefer explicit `identity.resource` hints for multi-tenant deployments,
  shared provider accounts, alias seat labels, or multiple pools on one
  entitlement.
- Register collector node/harness/probe tuples on entitlements when hints are
  not yet deployed; collector matches can disambiguate otherwise ambiguous
  candidates.
- Do not use emails, credential ids, tokens, cookies, or provider secrets as
  account/resource identifiers. Use opaque portfolio ids and operator labels.
- Do not sum remaining ratios across pools. A shared organization budget and an
  individual allowance are separate constraints even when both apply to one
  task.

## Validation

```bash
python scripts/validate_resource_identity.py
```

The validator uses synthetic loopback fixtures only. Positive cases cover one
entitlement observed through two harnesses and two hosts resolving to one pool,
separate overlapping windows, same-window duplicate count-once behavior,
authoritative same-timestamp reconciliation, and distinct entitlements remaining
distinct. Negative cases cover cross-tenant ambiguity, contradictory explicit
identity, unknown-scope strictness, and the absence of cross-pool summed
percentages.
