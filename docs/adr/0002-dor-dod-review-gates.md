# ADR 0002: DoR/DoD review gates give design principles teeth

- Status: Accepted
- Date: 2026-12-05
- Deciders: Metewright maintainers / fleet agents
- Related: [ADR 0001](0001-engineering-principles-and-storage-contract.md), [`../pr-review-rubric.md`](../pr-review-rubric.md), Underwright validation/review practice

## Context

ADR 0001 defines engineering principles (TDD, >=85% automated coverage, DDD boundaries, ABC interfaces, security/privacy, etc.). Principles without enforcement decay under schedule pressure and agent throughput: code can merge with missing tests, missing negative cases, leaked secrets, or concrete-only implementations that bypass contracts.

Underwright-style validation treats runnable proof as the acceptance artifact. The same needs to apply to design rules: they must be checked before work is accepted and before it is merged/closed.

## Decision

1. **Design recommendations have teeth when they gate merge and closure.**
   - ADR principles are not advisory once accepted; they are review/merge/closure criteria.
   - A PR/issue may not be closed as complete without evidence required by the applicable ADRs.

2. **Enforce at DoR, not just DoD.**
   - **DoR (Definition of Ready):** before implementation begins or a PR is marked ready for review, the work must name acceptance criteria, positive/negative test cases, validation command/script, affected layer, interface/ABC impact, and schema/security risks.
   - **DoD (Definition of Done):** before merge/closure, the work must provide passing validation evidence, coverage evidence, ADR/doc updates, and security/compatibility checks.
   - DoR prevents "we'll add tests later" drift; DoD prevents unproven merges.

3. **Use a PR review rubric as the enforcement surface.**
   - [`docs/pr-review-rubric.md`](../pr-review-rubric.md) is the canonical checklist.
   - Reviewers block merge/closure when an applicable gate fails.
   - N/A is allowed only with an explicit reason.

4. **Required evidence is executable where possible.**
   - Validation scripts/tests must print unambiguous PASS/FAIL and exit non-zero on failure.
   - Behavior changes require >=1 positive and >=1 negative case where possible.
   - If automation is impossible, record why, keep the item open/needs-spec, and provide the manual procedure.

## Consequences

- PR reviews become consistent and auditable; "looks fine" is insufficient.
- Some work will be blocked earlier (DoR), which reduces late rework and unsafe merges.
- Agents/contributors get a clear checklist for what "ready" and "done" mean.
- The rubric must evolve with new ADRs; when a new ADR is accepted, add/adjust rubric gates.

## Follow-up

- Add the rubric checklist to PR templates / review automation when available.
- Add CI coverage gate (`--cov-fail-under=85`) so coverage enforcement is mechanical.
- Add contract-test harness for `Store` implementations as the next storage backend is introduced.
