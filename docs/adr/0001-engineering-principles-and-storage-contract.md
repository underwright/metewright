# ADR 0001: Engineering principles and storage contract

- Status: Accepted
- Date: 2026-12-05
- Deciders: Metewright maintainers / fleet agents
- Related: `../prd.md`, `../observation-contract.md`, `../security-privacy-baseline.md`, `../../metewright/store.py`, Underwright `src/istore.ts` / `src/store.ts` / `src/pstore.ts`

## Context

Metewright is a capacity-intelligence service for AI agent fleets. It ingests sanitized observations, derives availability, predicts exhaustion, and exposes CLI/HTTP/MCP surfaces. The codebase is small but growing quickly (multiple probes, API, dashboard, allocation leases), so we need explicit guardrails to keep it correct, testable, and safe.

Underwright already uses a clear storage abstraction: `IStore` defines the control-plane contract; `SqliteStore` and `PgStore` implement it; call sites depend on the interface and `await` results so sync/async backends are interchangeable. Metewright currently uses a concrete `ObservationStore` backed directly by SQLite. That works for the MVP but couples domain/service code to one storage implementation.

We also need consistent engineering standards for new work (including agent-authored work): TDD, high automated coverage, DDD boundaries, ABC interfaces, and secure-by-default behavior.

## Decision

### 1. Follow a storage-contract pattern modeled on Underwright

- Define a storage interface as a Python ABC (`metewright.store.Store`).
- Keep `ObservationStore` as the SQLite implementation of that ABC (`SqliteStore` alias may be added when useful).
- Callers (CLI/API/service/MCP/probes orchestration) should depend on the `Store` contract, not SQLite details.
- New persistence backends must implement the ABC without changing callers.
- Storage methods must preserve existing contracts: sanitized payloads, idempotent ingest, append-only observation journal, explicit domain errors (`IdempotencyConflictError`, `LeaseUnavailableError`), and deterministic reads.

Target shape (Python equivalent of Underwright's `IStore` + implementations):

```text
Store (ABC)  <- domain/service callers depend on this
  ├─ ObservationStore / SqliteStore  (sqlite3, local MVP)
  └─ future PostgresStore             (same contract, different backend)
```

### 2. Use TDD as the default workflow

- For bugs/fixes: write or identify a failing test/validation case first (negative case reproduces the bug), then fix, then confirm the positive case passes.
- For features: add executable validation/tests in the same change as the feature.
- Every behavior change must include at least one positive case and one negative case where possible.
- Tests/validation scripts must print unambiguous PASS/FAIL and exit non-zero on failure.
- If a script/test is not possible (missing identity, destructive/shared-state side effects, no deployed surface), record why and the manual procedure; do not leave silent gaps.

### 3. Maintain high automated test coverage (>= 85%)

- Target: >= 85% line coverage overall for `metewright/` (unit + integration), with critical modules (store, derive, validation, security, ingest, probes mapping) not below 85%.
- New/changed code should not reduce coverage below the gate.
- Add a CI coverage gate (`pytest --cov=metewright --cov-fail-under=85`) as the test suite matures; until then, new modules must ship with focused unit tests and existing runnable validation scripts.
- Prefer fast deterministic unit tests over slow/environment-dependent tests.

### 4. Apply DDD boundaries

- **Domain:** observation/snapshot/quota/lease concepts, invariants, derivation, prediction rules. Pure logic where possible.
- **Application/services:** use cases (collect, ingest, derive availability, allocate, report status) orchestrate domain + ports.
- **Infrastructure/adapters:** SQLite store, CLI, HTTP server, MCP, provider probes, filesystem/env/clock.
- Keep domain rules independent of HTTP/CLI/MCP/SQLite formatting concerns.
- Model explicit domain value objects/entities where it clarifies invariants (identity, quota window, observation, snapshot, lease).
- Use ubiquitous language from the PRD/observation contract (`observation`, `signal`, `fresh/stale`, `provenance`, `reset_at`, `lease/allocation`).

### 5. Use ABCs (and small Protocols only when needed) for interfaces

- Use `abc.ABC` + `@abstractmethod` for runtime-enforceable ports/interfaces (storage, probe, clock/provider adapters where appropriate).
- Callers accept interface types (`Store`, probe base) rather than concrete implementations.
- Keep interfaces small and capability-focused; avoid god-interfaces.
- Dataclasses are preferred for value objects; mutable shared state is avoided in domain logic.

### 6. Best practices baseline

- **Correctness:** deterministic derivation; explicit unknown/stale states; never fabricate availability/quota/reset.
- **Security/privacy:** no credential storage/copying; redact secrets before persistence/logging; least-privilege tokens; safe defaults (loopback/private).
- **Typing & style:** type hints on public interfaces; ruff lint/format clean; small functions; no dead code.
- **Errors:** explicit domain errors; actionable messages; no silent swallowed exceptions.
- **Observability:** structured, sanitized logs/events; health/failure evidence recorded as observations.
- **Config:** validate config strictly; reject secret-like keys; keep config schema-versioned.
- **Docs:** README/quickstart/docs updated with behavior changes; ADR for significant decisions.
- **Compatibility:** schema/version changes are explicit and migration-aware.

## Recommendations (adopt as follow-up)

These are recommended guardrails not fully enforced yet:

1. Add `pytest` + `pytest-cov` and enforce `--cov-fail-under=85` in CI (keep existing validation scripts as integration/contract checks).
2. Add `mypy` (or pyright) for typed public interfaces and CI type checking.
3. Split `ObservationStore` by responsibility as it grows (observation journal repo, lease repo, query/read models) behind the `Store`/repository ABCs.
4. Introduce domain dataclasses/value objects for identity/window/signal/provenance to reduce dict-shape bugs.
5. Add contract tests that run the same suite against any `Store` implementation (SQLite now, future backends later).
6. Add a thin application/service layer so CLI/HTTP/MCP call use cases instead of reaching into storage details.
7. Add structured logging with redaction and correlation IDs (request/probe/observation id).
8. Add migration tooling for SQLite schema versions (forward-only, tested).
9. Add dependency-injection wiring (construct store/probes/services once; pass interfaces).
10. Add property-based tests for derivation/reset/prediction invariants (Hypothesis) where valuable.
11. Add performance/regression checks for journal growth and dashboard/status queries.
12. Add release discipline: changelog, semver tags, compatibility notes for schema/config changes.
13. Keep probe adapters isolated; each probe gets fixture-based contract tests and a live smoke path.
14. Prefer pure functions for derivation/prediction; isolate time/IO behind injectable ports.

## Consequences

- New code has a clear standard: tests first/with change, ABC interfaces, DDD boundaries, >=85% coverage target.
- Storage backend can evolve (e.g., Postgres) without rewriting CLI/API/MCP logic, following Underwright's proven pattern.
- Slight upfront design overhead, but lower regression risk and safer agent contributions.
- Existing code can migrate incrementally: first interface adoption, then coverage gate, then deeper module splits.

## Migration plan

1. Keep `ObservationStore` as the SQLite implementation of `Store` (done in this ADR's initial code alignment).
2. Add `SqliteStore = ObservationStore` alias and type callers to `Store`.
3. Add pytest/cov gate and backfill unit tests to >=85%.
4. Extract repository/use-case boundaries where modules mix domain and IO.
5. Add contract tests for `Store` implementations before introducing any new backend.
