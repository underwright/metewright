# ADR 0007: Model catalog snapshots and access overlays

- Status: Proposed (becomes Accepted when this PR merges)
- Date: 2026-12-31
- Deciders: Metewright maintainers
- Related: #195, #200, #203, [ADR 0004](0004-portfolio-registry-identity-and-consent.md), [ADR 0005](0005-canonical-resource-identity-and-pool-resolution.md), [security baseline](../security-privacy-baseline.md)

## Context

Preflight and admission decisions need model capability, route, harness, price,
and entitlement evidence. Public provider catalogs change over time and often do
not publish complete pricing or access facts. Treating missing facts as zero, or
treating public model existence as user access, would create materially unsafe
capacity decisions. At the same time, tenants need private negotiated or internal
overrides that must survive public-catalog refreshes, and decisions made against
older catalog states must remain explainable.

## Decision

1. Store public catalog imports as immutable, content-addressed snapshots in both
   store backends. A candidate key hashes provider, route/deployment,
   model/version, harness/version, entitlement/billing reference, and
   configuration. Snapshot diffs compare raw public facts only.
2. Represent every fact as `value + provenance`, with source URL, fetched-at,
   effective date, and evidence kind. Public imports may use only `declared` or
   `observed`; `override` is reserved for tenant/org overlay records. Unknown
   facts stay unknown/null; they are never zero-filled.
3. Keep tenant/org overrides in separate append-versioned rows. Public refreshes
   never mutate them. Appends are partial field revisions merged field-wise in
   sequence order, with server-generated append timestamps rather than caller
   control over historical visibility. Current reads apply new overrides
   immediately; historical reads apply only override versions visible at the
   historical snapshot import time, while overridden responses retain the
   underlying public value/provenance for audit.
4. Overlay portfolio entitlements as evidence rather than identity proof. Public
   catalog rows without matching entitlement evidence are `unknown`; matching
   active subscription entitlements with explicit model/harness mappings are
   `accessible`; revoked/unmapped/route-incompatible evidence is
   `not-accessible`. Subscription entitlement evidence must never make an API
   route silently accessible. Overlay visibility uses the portfolio registry's
   tenant/member read scoping, so another member's private entitlement does not
   leak into catalog accessibility responses.
5. Import adapters are offline normalizers for pinned fixtures. Live provider
   calls and provider credentials are out of scope. LiteLLM cost-map import is
   supported only from pinned snapshots where the license permits reuse.

## Consequences

- Catalog consumers can distinguish capability evidence from access evidence and
  can re-explain decisions against retained snapshots.
- Unknown pricing has a machine-readable end-to-end representation, preventing
  accidental zero-cost ranking.
- Public data refreshes are safe to automate because they cannot overwrite tenant
  facts.
- The overlay intentionally depends on the portfolio registry but does not widen
  its trust boundary: principal headers are still local/proxy assertions, not
  credentials.
- This slice does not yet consume catalog facts in pick/preflight/admission;
  those integrations are later roadmap work.
