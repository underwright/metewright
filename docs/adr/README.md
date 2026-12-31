# Architecture Decision Records (ADRs)

This directory memorializes Metewright's guiding principles and significant technical decisions.

## Rules

- Use ADRs for decisions that affect architecture, interfaces, storage, security, testing standards, or operator-visible behavior.
- New significant work should either follow an existing ADR or propose a new one.
- ADRs are small, dated, and specific: context, decision, consequences.
- Superseded ADRs stay in the tree with a `Superseded` status.

## Index

| ADR | Status | Title |
|---|---|---|
| [0001](0001-engineering-principles-and-storage-contract.md) | Accepted | Engineering principles and storage contract |
| [0002](0002-dor-dod-review-gates.md) | Accepted | DoR/DoD review gates give design principles teeth |
| [0003](0003-build-adopt-competitor-spike.md) | Proposed | Build, adopt or compose: competitor spike decision |
| [0004](0004-portfolio-registry-identity-and-consent.md) | Proposed | Portfolio registry identity, consent, and migration boundary |
| [0005](0005-canonical-resource-identity-and-pool-resolution.md) | Proposed | Canonical resource identity and shared-pool resolution |
| [0006](0006-deterministic-preflight-contract.md) | Proposed | Deterministic typed-demand preflight contract |
| [0007](0007-model-catalog-snapshots-and-access-overlays.md) | Proposed | Model catalog snapshots and access overlays |

## Enforcement

- PR review rubric (merge/closure gate): [`../pr-review-rubric.md`](../pr-review-rubric.md)
- DoR is required before implementation/review-ready; DoD is required before merge/closure.
