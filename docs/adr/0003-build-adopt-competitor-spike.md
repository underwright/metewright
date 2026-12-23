# ADR 0003: Build, adopt or compose: competitor spike decision

- Status: Proposed (becomes Accepted when this PR merges)
- Date: 2026-12-23
- Deciders: Metewright maintainers
- Spike: gh-metewright-199 (job job-4af57d93, claude@alandennis)
- Related: [paper §3.4 and §9–10](../competitive-analysis-and-roadmap.md), [comparison matrix](../competitive-spike/comparison-matrix.md), [ADR 0002](0002-dor-dod-review-gates.md), #194 (factory fixture), #189 (simulator and replay fixtures)

## Context

The roadmap paper (§3.4) makes the investment in P1/P2 work conditional. Two competitors overlap substantially with the differentiated core: Team AI Quota covers fleet monitoring, headroom routing and exhaustion estimates; AgentCompass-Router covers full-task model choice and rolling limits; open-agent-router adds shared pool semantics and a deterministic policy. The paper set a gate: continue, adopt or compose only after a short comparative evaluation on identical, credential-free fixtures.

This ADR records that evaluation. It used a synthetic five-person factory fixture (`examples/competitor-spike/factory-5x7.json`: five members, seven entitlements each, no credentials) and seven scenarios that each rival's documented interface can or cannot express. Rival revisions are pinned, and the rival evidence is in `examples/competitor-spike/rival-evidence/`.

## Pinned versions

| Project | Repo | Pinned commit | License |
| --- | --- | --- | --- |
| Team AI Quota | braitoli/team-ai-quota | `70d14a869d70` | MIT |
| AgentCompass-Router | akiiwa-games/AgentCompass-Router | `fd5932cd0877` | MIT |
| open-agent-router | kdenischenko/open-agent-router | `828fb31b984d` | MIT |

## Evidence

Metewright cells are live replays from this checkout. Rival cells are source-review claims with file:line citations, plus a full test run or a command probe where one was possible. Only the Metewright cells and the rival test runs were executed; every other rival cell is source-only, and the matrix says so.

| Scenario | Dimension | Metewright | Team AI Quota | AgentCompass-Router | open-agent-router |
| --- | --- | --- | --- | --- | --- |
| S1 | shared-entitlement identity | executed-pass | source-only | not-representable | source-only |
| S2 | overlapping windows | executed-pass | source-only | source-only | source-only |
| S3 | concurrent admission | executed-pass | not-representable | not-representable | not-representable |
| S4 | forecast honesty under hidden quota | executed-pass | source-only | source-only | source-only |
| S5 | stale / missing telemetry | executed-pass | source-only | source-only | source-only |
| S6 | standalone (no orchestrator) | executed-pass | source-only | source-only | source-only |
| S7 | owner-scoped reservation | not-run | unsupported | unsupported | unsupported |

Notes on the rival cells:

- **Team AI Quota** full test run: 168 of 171 node tests pass, 0 fail, 3 skipped; client suite 190 tests OK.
- **AgentCompass-Router** command probe: `agentcompass plan --dry-run` on the S6 task exits 2 with no eligible bundle, so it is not an offline pass.
- **open-agent-router** full pytest run: 4492 passed, 76 skipped, 3 deselected (the pyproject addopts exclude the bench and smoke markers). Command probe: `advice` on a fresh home exits 5 with "gateway unavailable" unless `agent-router serve` is running.
- **Metewright S7** is not-run: there is no owner or member model yet; it is scoped by #194.

## Decision

### The five dimensions

1. **Shared-entitlement identity.** Metewright counts one entitlement once across two devices (S1 executed-pass). Team AI Quota keys state by account and open-agent-router keeps one latest observation per pool and window; both count once from source, but neither was executed on the fixture. This is not a differentiator on current evidence.

2. **Overlapping windows.** Metewright lets a 7d window at 96 percent govern over a healthy 5h window (S2 executed-pass). Team AI Quota's weekly cap forces `free_now` to 0 and open-agent-router blocks the pool at or above a window's `block_at`; both are source-only. Overlapping windows are shipped by rivals in source, so this is not a differentiator either.

3. **Concurrent admission.** Metewright admits at most five of eight concurrent 20-unit grants against 100 units, exactly the capacity (S3 executed-pass: eight threads on a barrier, each with its own store connection, against one SQLite lease store). Team AI Quota and AgentCompass-Router cannot represent unit grants or reservations, and open-agent-router caps job counts (`max_parallel`) rather than units. This is the clearest differentiator in the evidence.

4. **Forecast honesty under hidden quota.** Metewright produces no exhaustion projection without usage numbers (S4 executed-pass). AgentCompass-Router excludes an unknown seat as `capacity_unknown`, which is the most conservative source-only behaviour. Open-agent-router reports unknown windows as unknown but keeps the route as a last-ranked fallback, and estimates USD used share from local spend (flagged `estimated=true`). Team AI Quota leaves exhaustion null for auth-only rows. On this dimension open-agent-router is weakest.

5. **Standalone (no orchestrator).** Metewright's `pick --json` runs offline on the fixture and names the seat (S6 executed-pass). Open-agent-router's route choice needs its running gateway and exits 5 without it; AgentCompass-Router's dry-run plan has no eligible bundle; Team AI Quota's route is a local read but was not executed here.

No rival meets all the paper's gates, so the adopt branch of the decision rule does not apply.

- Gate C (independent clients perform concurrent preflight and reservation against overlapping windows without extra local grants) is the one gate with executed evidence, and only for Metewright (S2 and S3). No rival shows it.
- Gate E (a manifest plans without running tasks, and two independent consumers get consistent reason-coded decisions and reservations) is not shown by any rival.
- Gate B (one seat across two devices adds no quota) is executed only for Metewright.

### Go / no-go per roadmap item

Decision rule (paper §3.4): adopt an alternative only if it meets gates A–F by configuration or a small upstream-compatible change with materially lower maintenance; otherwise continue the focused roadmap and compose with rivals where they are stronger.

- **#153 rate-limit capacity class (P0, closed): GO.** Continue as a P0 admission slice. The spike does not score RPM/TPM ceilings, so this is not evidence either way about rivals; it is a roadmap decision.
- **#156 concurrency capacity class (P0, closed): GO.** Concurrent admission is the spike's clearest differentiator (dimension 3). Rivals cannot express unit reservations, and open-agent-router's job caps are not equivalent.
- **#161 fairness and pacing for pooled seats (P1, open): GO, after #194.** Owner-scoped reservation (S7) is unsupported in every rival and not yet run for Metewright, so per-consumer shares are an open gap in all four projects. Start after the owner and member model in #194 exists.
- **#204 task-to-model recommendation (P1, open): NO-GO for building in Metewright.** Per paper §3.4, AgentCompass-Router already covers full-task choice, capability profiles and task demand classification, and open-agent-router covers personal task-to-model routing. This spike did not score that area, so the decision rests on the paper's source review. Compose or adopt instead of building.
- **#205 scenario planner, POST /v1/plan (P1, open): GO, narrowly.** The planner should reuse Metewright's own forecasts and keep the dimension-4 rule: no exhaustion projection without usage numbers. No rival was scored for demand envelopes, so this GO rests on the roadmap's own gate, not on rival evidence.
- **#207 probe plugin SDK and adapter lifecycle (P2, open): NO-GO for now.** Defer until P0 admission runs on the fixture and the S1–S7 contract is stable. open-agent-router's in-tree usage-source registry is prior art to study, not a reason to build the SDK now.
- **#208 external gateway metrics ingest and FinOps/calendar exports (P2, open): NO-GO.** Paper §3.4 excludes a general FinOps ledger and says to integrate gateways (§3.2) rather than recreate them. Revisit only on a design-partner request.

Overall investment: continue the focused roadmap for the admission core and fairness. Compose with the rivals for task routing and dashboards. Do not adopt any rival now.

## Consequences

- The validator (`scripts/validate_competitor_spike.py`) is the reproducible check: it replays the fixture, regenerates the matrix, and fails on fabricated rival scores, drifted pins and missing decisions. It needs `requirements-dev.txt` installed and runs offline with no credentials.
- The rival cells are mostly source-only. Executing the scenarios on each rival against the shared fixture is follow-up work and would change the status column.
- Engineering hours to reach each acceptance condition were not recorded in this spike, so the paper's cost comparison (§3.4) is not complete.
- The decisions are conditional on the cited issues. Each row names the issue it decides; those issues should be linked to this ADR when it merges.
