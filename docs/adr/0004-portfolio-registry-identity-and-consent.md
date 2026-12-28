# ADR 0004: Portfolio registry identity, consent, and migration boundary

- Status: Proposed (becomes Accepted when this PR merges)
- Date: 2026-12-27
- Deciders: Metewright maintainers
- Related: #194, #195, paper §4.5, [ADR 0001](0001-engineering-principles-and-storage-contract.md), [security baseline](../security-privacy-baseline.md)

## Context

Metewright's seat registry keyed capacity by `(provider, account, seat)` with no owner. The roadmap requires a developer subscription portfolio before team views, owner-scoped assignment, or reservations: tenant/member identity, owned entitlements, resource-pool mappings, collector registrations, consent/sharing policy, and revocation must exist in the first data schema. Retrofitting ownership after reservations would make privacy and double-counting defects expensive to correct.

The service still has only bearer transport authorization; it is not an identity provider and must not become a credential broker.

## Decision

1. Store portfolio ownership as first-class relational state in both backends: members, entitlements, entitlement-to-pool mappings, collector registrations, policies, and audit events. Rows carry normalized JSON for additive non-secret metadata while index columns cover tenant, owner, canonical seat, pool, and privacy lookups.
2. Treat harness, node, device, and collector identity as observations/registrations over one entitlement, not as new resource pools. Canonical `(tenant, provider, account, seat)` enrollment is unique; the implicit migration uses deterministic opaque IDs so duplicate devices do not double-count capacity.
3. Keep bearer transport authorization separate from caller principal assertions. `X-Metewright-Tenant` and `X-Metewright-Member` identify the visibility principal for scoped reads, but are trusted local/proxy assertions and never credentials. Private records owned by another member are indistinguishable from absent records.
4. Model consent as policy state independent of transport authorization. Shared modes (`view_only_bands`, `assignable`, `shared_pool`) may be visible to active same-tenant members; `private` and revoked consent are owner-only. Revocation is audited.
5. Migrate existing config/registry seats into an implicit `default` tenant and `default` member. Single-user operation remains a degenerate portfolio of one and existing seat behavior is unchanged.
6. Reject credential-like keys recursively in every portfolio document. The registry stores labels, provenance, policy, and declared metadata only.

## Consequences

- Future portfolio views, canonical resource identity (#200), entitlement catalog overlays (#203), and owner-scoped reservations (#198) can depend on the Store ABC rather than SQLite/Postgres details.
- Portfolio audit events are sensitive because they can reveal private entitlement existence, so audit reads require write-scope authorization even though they use GET.
- The principal-header trust boundary must be enforced by deployment: a remote proxy strips client-supplied principal headers and re-adds authenticated values. Loopback single-user operation remains trusted-local by design.
- This slice does not implement team capacity aggregation, authenticated per-member collection, or owner-scoped reservation enforcement; those are child slices #196–#198.
