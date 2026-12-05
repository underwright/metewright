# PR Review Rubric (ADR-enforced)

This rubric is a **merge/closure gate**. Design recommendations have teeth only when they block merge and closure. Reviewers apply this rubric during **Definition of Ready (DoR)** (before implementation starts / before a PR is considered ready for review) and during **Definition of Done (DoD)** (before merge/close).

Source of truth for principles: [`docs/adr/`](adr/README.md), especially [ADR 0001](adr/0001-engineering-principles-and-storage-contract.md) and [ADR 0002](adr/0002-dor-dod-review-gates.md).

## How to use

- **DoR (before coding / before review-ready):** the issue/PR description must show the work is shaped and testable. Missing DoR items mean "not ready" — do not start risky implementation or request merge review yet.
- **DoD (before merge/close):** every applicable item must pass. A failing/unknown item blocks merge/closure.
- **Evidence over assertion:** link the test/validation output, script path, or artifact. "Should work" is not evidence.
- **N/A is explicit:** mark N/A only with a reason.

## Gate checklist

| # | Gate | DoR (ready to start/review) | DoD (ready to merge/close) | Blocks when |
|---|---|---|---|---|
| 1 | Problem/acceptance | Issue states problem/use case, scope/non-scope, acceptance criteria, affected surface, related issues/PRs. | PR/issue states what changed and maps to acceptance criteria. | Missing acceptance criteria or unclear scope. |
| 2 | TDD / tests first | Test plan names positive + negative cases; for bugs, failing repro case identified before fix. | Automated tests/validation added or updated in same change; negative case fails before fix / passes after (or is demonstrated by commit evidence). | Behavior change has no executable test/validation. |
| 3 | Validation script (user acceptance) | Validation command/script path named. | Runnable validation exists (`scripts/validate_*.py` or equivalent), includes >=1 positive and >=1 negative case where possible, prints unambiguous PASS/FAIL, exits non-zero on failure, declares requirements, covers setup/teardown or states "none". | No runnable proof; or script missing negative case without justification. |
| 4 | Coverage >= 85% | Test scope identifies modules impacted and how coverage will be kept >=85%. | Coverage for changed/new `metewright/` code is >=85% (or not reduced below gate); critical modules (store/derive/validation/security/ingest/probes mapping) remain >=85%. CI coverage gate passes when present. | Coverage below 85% or no evidence for new/changed logic. |
| 5 | DDD boundaries | Change states which layer it touches: domain / application-service / infrastructure-adapter. | Domain rules remain pure/deterministic where possible; IO/HTTP/CLI/MCP/SQLite concerns stay in adapters; new use case logic is not buried in transport/storage glue. | Business rules leaked into adapters or adapters coupled across layers unnecessarily. |
| 6 | ABC/interface contract | New port/capability names the interface (ABC) and concrete implementation. | Callers depend on ABC/Protocol contract; concrete implementations satisfy the ABC; contract tests cover behavior. No direct dependency on SQLite/provider-specific details when an interface exists. | New capability added as concrete-only code with no contract, or caller coupled to implementation details. |
| 7 | Security/privacy | Threats/secrets considered; no credential capture planned. | No credentials/tokens/secret material stored, logged, or copied into fixtures/docs; redaction/sanitization preserved; least-privilege/default-safe behavior; config rejects secret-like keys. | Secret leakage risk, unsafe default, or missing redaction. |
| 8 | Contract/schema compatibility | Schema/config/API changes identified; migration/compat plan noted. | Schema versions/config validation/docs updated; migrations are forward-only and tested; backward compatibility or explicit breakage noted. | Silent schema/config break or unversioned contract change. |
| 9 | Errors & observability | Failure modes named (timeouts, conflicts, stale/missing evidence). | Errors are explicit/actionable (typed domain errors where appropriate); no silent swallow; logs/events are structured and sanitized; unknown/stale states remain explicit (no fabricated availability/quota/reset). | Silent failure, fabricated state, or opaque error. |
| 10 | Docs/ADR | Docs/ADR impact identified. | README/docs updated for behavior changes; significant design decision added/updated as ADR (or existing ADR referenced). | User-visible/architectural change with no doc/ADR. |
| 11 | CI / hygiene | Local validation command listed. | Lint/format/compile/tests/validation scripts pass; no unrelated changes; commit/PR is reviewable and scoped. | Failing checks or scope creep that prevents safe review. |
| 12 | Deployment/rollout (when applicable) | Rollout/rollback/validation target named, or "no deploy" stated. | Deployed-surface changes include post-deploy validation evidence or an explicit reason it cannot be automated plus manual procedure. No silent closure without evidence. | Deployed change closed without validation evidence. |

## Reviewer decision rules

- **Block merge/closure** if any applicable gate fails.
- **Block "Ready"** if DoR gates 1-3, 6, or 8 are missing for non-trivial work.
- **Request changes** when evidence is missing but fix is straightforward.
- **Escalate** when a security/privacy invariant is at risk.

## Minimal PR evidence block

Copy into PR descriptions:

```md
## ADR / design
- ADRs: [0001](docs/adr/0001-engineering-principles-and-storage-contract.md), ...
- Layer: domain | application | infrastructure
- Interface/ABC: <name or N/A>

## Validation (TDD / acceptance)
- Positive case:
- Negative case:
- Command: `python3 scripts/validate_...py`
- Result: PASS (paste output summary)

## Coverage
- New/changed module coverage: <n%> (target >=85%)
- Critical modules >=85%: yes/no

## Risk / compatibility
- Schema/config/API change: yes/no
- Security/privacy impact: <none or details>
- Rollout/rollback/post-deploy validation: <details or N/A>
```
