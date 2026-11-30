# PRD — Metewright

Status: draft v0.1 · 2026-11-30

## Problem

Agent fleets increasingly run on subscription seats — Claude, ChatGPT/Codex,
Copilot, Grok — rather than metered API keys. Those seats carry rolling
windows, weekly budgets, monthly credits, and reset times that are partially
hidden from any orchestrator. The consequences:

- Orchestrators pick providers by fixed order and discover exhaustion only
  when a run fails mid-task — costing retries, context loss, and dead work.
- Quota that resets unused is wasted; quota that exhausts mid-task is worse
  than quota that was never allocated.
- Existing LLM tooling (gateways, observability platforms) solves metered
  spend behind a proxy — not subscription seats, rolling windows, and
  multi-machine fleets of independent CLI agents.

## Product

A small, standalone, open-source **capacity intelligence service** — not an
agent, not a gateway, not a proxy — that answers one question well:

> Which provider/account/seat is usable right now, when does constrained
> capacity reset, when will it exhaust, and how confident are we?

Core mechanics: normalized quota snapshots with strict separation of facts,
inference, and unknowns; harness-local probes reporting sanitized metadata
(never a credential store); passive observation ingestion; deterministic
burn-rate prediction; pre-flight allocation advice with short-lived leases;
a minimal dashboard.

Orchestrator-neutral by design. Underwright and Omnigent are reference
consumers, not owners.

## Users

- Solo devs running agent fleets across providers/machines (today)
- Agent orchestrators needing pre-flight capacity decisions (near term —
  Underwright is the first integration)
- Teams pooling subscription seats who need fairness and pacing (mid term)

## Non-goals

- **Never a credential store.** Credentials live on the machine that owns
  them; only sanitized metadata travels.
- Not an LLM proxy/gateway — no model traffic passes through.
- Not a billing or spend-tracking system.
- Not an observability/analytics platform.
- Not a quality evaluator of agent output — consumption facts only;
  quality belongs to orchestrators (joined via allocation IDs).
- No ML prediction in the core — deterministic estimation with explicit
  confidence.

## Design principles

1. **Never claim more certainty than the provider gives.** Unknown is a
   first-class representable state; stale data is labeled stale.
2. **Facts, inference, and unknowns are always distinguished** — every value
   carries provenance (official API, probe, observed failure, manual,
   inferred) and freshness.
3. **Cold-start honesty** — insufficient history means no prediction, never
   a fabricated one.
4. **Extensible signal model** — quota is the first capacity class, not the
   only one; the schema admits rate limits, credits, concurrency, and local
   compute without migration.
5. **Automation emits canonical state** — observation ingestion is a
   machine interface first; agents and humans are secondary sources.

## Success metrics

- Allocation failures avoided: tasks started on seats that exhausted
  mid-run (before vs after)
- Forecast accuracy: predicted exhaustion vs observed, per confidence tier
- Utilization uplift: percentage of reset-window capacity actually consumed
  (waste reduction)
- Staleness discipline: fraction of served decisions backed by fresh data
- Adoption: second orchestrator consumer integrated beyond Underwright

## Phases

1. **MVP loop** — snapshot model (#1), service scaffold (#2), collector
   research (#3), minimal API (#4): one seat, one harness, real availability
   flowing. Validation: an orchestrator can ask "is this seat usable?" and
   get a correct, provenance-tagged answer.
2. **Intelligence** — prediction engine (#5), reset-time parser (#10),
   capability metadata (#11), dashboard (#6). Validation: forecast accuracy
   measurable against reality.
3. **Allocation** — leases + allocation-ID contract (#7), Underwright
   adapter (#8), MCP surface (#9). Validation: parallel agents stop
   colliding on the same capacity; cross-system value analysis possible.
4. **Capacity management** — expansion classes per vision issue #13:
   rate limits, credit expiry, cost budgets, concurrency, local compute,
   capability fit. Gated on MVP evidence, not enthusiasm.

## Relationships

- **Underwright** — consumes availability for quota-aware dispatch; reports
  failure observations back. First reference consumer.
- **Omnigent** — consults before harness selection, reports outcomes against
  allocation IDs. Quality evaluation stays on its side of the boundary.
- **Prior art** — quota-balancer (AGPL, alpha) closest architecturally;
  agent-usage, cclimits, OpenQuota as collection-method references. See
  issue #3 for the survey. Differentiation: fleet-wide prediction +
  orchestrator-facing allocation as a permissively-licensed service.
