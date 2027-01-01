# Metewright

[![CI](https://github.com/underwright/metewright/actions/workflows/ci.yml/badge.svg)](https://github.com/underwright/metewright/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**Measure, predict, and allocate agent capacity.**

Metewright is a small, standalone, open-source capacity intelligence service
for AI agent fleets. It answers one question well:

> **Which provider / account / seat is usable right now, when does constrained
> capacity reset, and how confident are we?**

It is orchestrator-neutral by design. It integrates with
[Underwright](https://github.com/underwright/underwright) and Omnigent as
reference consumers, but it is useful on its own — for humans, scripts, other
orchestrators, and agents — through a small CLI, a JSON API, and a simple web
dashboard.

## Install and operate

Metewright's supported operator distribution path is **pipx** from PyPI:

```bash
pipx install metewright          # or: pipx install 'metewright==0.1.0'
metewright init
metewright status
metewright serve --host 127.0.0.1 --port 8780
```

A tagged GitHub ref works too when you need a pre-release or fork:

```bash
pipx install 'git+https://github.com/underwright/metewright.git@v0.1.0'
```

Node-centric environments can also use the npm launcher shim — `npx metewright` (package
[`metewright`](https://www.npmjs.com/package/metewright), source in [`packaging/npm`](packaging/npm)) —
which delegates to a real install or runs the pipx install for you.

The full operator quickstart, upgrade notes, credential-free example configuration, and local-first
security boundary live in [`docs/operator-quickstart.md`](docs/operator-quickstart.md). Validate packaging
and the clean-environment quickstart with:

```bash
python scripts/validate_packaging.py
```

## Why it exists

Agent systems increasingly run on **subscription seats** (Claude, ChatGPT /
Codex, Copilot, Grok, …) rather than metered API keys. Those seats have rolling
windows, weekly budgets, monthly credits, and reset times that are partially
hidden from the orchestrator. The result:

- Orchestrators pick providers by fixed order and discover exhaustion only
  when a run fails mid-task.
- Quota that resets unused is wasted; quota that runs out mid-task costs
  retries, context loss, and failed work.
- Existing LLM tooling (LiteLLM, API gateways, observability platforms) solves
  *metered spend* — not subscription seats, rolling windows, and multi-machine
  agent fleets.

Metewright is the missing layer: **distributed quota inventory + pre-flight
allocation + reset/exhaustion prediction**, exposed as a service any
orchestrator can consult.

## Current capabilities

- **Observation contract + local store**: validates and appends `metewright.observation.v1` records to an append-only journal (SQLite default; Postgres optional) with idempotency/conflict handling.
- **Multi-window, multi-pool quota status**: `metewright quotas` shows every reported quota window per seat, including *independent pools* a provider reports separately (e.g. Antigravity's "Gemini Models" vs "Claude and GPT models" buckets) — a seat derives from its least restrictive pool rather than collapsing to the worst single window.
- **Timeseries history**: `metewright history` returns `metewright.history.v1` readings (`captured_at`, `observed_at`, window/unit/used/limit/reset/facts) for correlation and time-series analysis; repeated polls retain distinct captures.
- **Derived status/availability**: `status`/`availability` expose explicit state, freshness, provenance, and reset evidence; unknown/stale data is never silently promoted to usable.
- **Canonical resource identity**: `GET /v1/status` additionally exposes `resource_pools` — portfolio-resolved pool derivations where harness/host are observer dimensions rather than new capacity, overlapping windows remain separate constraints, and unresolved/ambiguous/conflicting identity is explicit unknown-scope instead of merged headroom. See [`docs/resource-identity.md`](docs/resource-identity.md).
- **Versioned model catalog**: pinned offline imports retain immutable provider/route/model/harness/entitlement catalog snapshots with per-field provenance, tenant/org overrides that public refreshes cannot clobber, explicit unknown pricing, historical diffs, and portfolio-evidence accessibility overlays. See [`docs/model-catalog.md`](docs/model-catalog.md).
- **Declared cost/billing**: `plan.billing` on a seat records subscription cost (`amount`/`currency`/`period`), the next billing event (`renews_at`), and seats covered; `GET /v1/status` rolls it up as `fleet.cost` (monthly-equivalent spend per currency + upcoming renewals) — first step of the cost capacity class.
- **Required-agent status**: `metewright agents-status` maps an explicit `harness@node` list to seat identities and returns `metewright.agents-status.v1` (`status`, `launchable`, reasons, freshness, reset, every quota window); missing/stale/conflicting evidence is never launchable.
- **Seat-state transition alerts**: an opt-in `alerts` config block emits one signal per transition into `expired`/`exhausted`/`disabled`, and `recovered` when a seat leaves an alert state for `available` *or* `constrained` (near limit, but usable again). Sinks: `log`, `stdout`, `webhook` (JSON POST); per-seat cooldown dedupes repeats, `recovered` always fires, and every emission is journaled as an `alert_emit` observation — so shipped fleets see alerts at the aggregation plane — while failed webhook deliveries persist for bounded retry. See [`docs/alerts.md`](docs/alerts.md).
- **Collection/probes**: config-driven probes (`collect`, `monitor`, `quotas`) — Claude Code, Codex app-server, GitHub Copilot, Antigravity (agy), Muse, Kimi, opencode, Grok, Cursor, Qoder, Cline, command-code, Devin, Perplexity, and Kilo ship today; harness-local and non-generative wherever the provider exposes a usage surface. `metewright canary` additionally makes a rate-limited functional call that proves a seat actually works, not just that quota evidence looks healthy.
- **Operational seat management**: dashboard/API seat edits change collection behavior, not just the read view. `PUT /v1/seats` applies an explicit `disabled` (true *or* false) and answers `collecting`/`collection_note` — a registration without probe bindings says so instead of silently never collecting. A disabled seat stops journaling and stays visible in status as `disabled` (excluded from pick and fleet cost); re-enabling resumes collection. A running `monitor`/`collect` reloads config each cycle (keeping the last valid document on a bad manual edit) and re-filters registry-disabled seats, so edits take effect without a collector restart. Account-less seats keep one null-account identity from registry/config through observations to status. Validate with `python scripts/validate_seat_editing.py`.
- **Local-compute capacity**: node-bound local-model seats (Ollama, llama.cpp, vLLM) report a `local_compute` signal (VRAM/memory headroom, CPU load); unmeasured resources are explicit nulls, never read as free capacity, and pick can require a `min_vram_bytes` footprint. See [`docs/local-compute.md`](docs/local-compute.md).
- **Observation export (`ship`)**: `metewright ship` forwards journaled observations outbox-style to a central aggregation plane (e.g. an Underwright control plane), with batch sizing, timeout, and HA endpoint failover.
- **Retention**: a prune policy (`--prune-interval-seconds` / config `retention`) deletes aged health/observation rows and writes rollups so long-run fleets stay queryable.
- **HTTP API + dashboard + MCP**: local `/v1` JSON API (status, quotas, forecast, seat registry, snapshots/timeline, per-seat series, history, annotations, agents-status, on-demand collect, pick/lease, metrics, and read/write operator config), a standalone dashboard, and MCP tools (`quota_status`, `quota_forecast`, `agents_status`, `seat_series`, `fleet_snapshots`, `register_seat`, `disable_seat`, `annotate_observation`, `report_quota_observation`, `pick_capacity`, `current_quotas`, `collect_now`) over stdio or streamable-HTTP (`metewright mcp --http HOST:PORT`) with a read/write bearer-token split.
- **Allocation/prediction primitives**: advisory pick/lease/consumption endpoints (plus orchestrator-reported fit/outcome at `POST /v1/allocations/{id}/fit`, used for ranking only), a `metewright pick` CLI (`--command` prints the top candidate's launch string), and deterministic burn-rate/reset parsing utilities including credit-evaporation forecasting.
- **Storage backends**: SQLite (`store.backend=sqlite`, default) or Postgres (`store.backend=postgres`, DSN) with table-prefix coexistence for shared databases.

## What it is (and is not)

| It is | It is not |
|---|---|
| A capacity intelligence service | A credential store |
| A pre-flight advisor for orchestrators | An LLM proxy or gateway |
| A passive observer + active prober | A billing or spend-tracking system |
| Honest about facts vs inference | A claim of certainty providers don't offer |
| A small standalone daemon + UI | A multi-tenant SaaS or analytics platform |

**Never a credential store.** Credentials stay on the machine that owns them.
Harness-local probes report only sanitized quota metadata to the service.

## Core model

Every provider/account/seat is normalized into a snapshot. The wire format is
published as [`schemas/snapshot.schema.json`](schemas/snapshot.schema.json); a
complete example lives at
[`examples/snapshots/valid-claude-work.json`](examples/snapshots/valid-claude-work.json).
At a glance:

```jsonc
{
  "identity": { "provider": "claude", "account": "work", "seat": "primary" },
  "state": {
    "value": "available | constrained | exhausted | expired | disabled | unknown",
    "provenance": { "kind": "probe", "source": "claude-code-usage-probe" },
    "observed_at": "2026-11-30T05:58:00Z",
    "stale_after": "2026-11-30T06:58:00Z"
  },
  "reset_at": { "value": "2026-12-01T00:00:00Z | null" },
  "signals": [
    {
      "type": "quota_usage",
      "unit": "requests",
      "window": { "kind": "rolling", "duration": "PT5H" },
      "facts": { "used": 73, "limit": 100 }
    }
  ],
  "prediction": null
}
```

The central discipline: **facts, inference, and unknowns are always
distinguished.** Every substantive value carries provenance and freshness;
unknowns are explicit nulls or structured unknown states, never sentinel
strings or fabricated certainty. Validate the schema fixtures with:

```bash
python scripts/validate_snapshot.py
```

Observations are the immutable factual inputs to that snapshot model. Their
envelope, failure taxonomy, and deterministic derivation rules are defined in
[`docs/observation-contract.md`](docs/observation-contract.md) and validated
with:

```bash
python scripts/validate_observation.py
```

## Data sources

1. **Official APIs** where providers expose them.
2. **Cheap probes** — harness-local, non-generative where possible.
3. **Passive observations** — classified failures (`429`, "usage limit
   reached", "resets at …") reported by orchestrators and agents.
4. **Manual attestation** — an operator marks a seat state explicitly.

The collection-method research and v1 probe recommendation live in
[`docs/quota-collection-research.md`](docs/quota-collection-research.md).

## Service scaffold

The implementation language is **Python**. The schema/validation tooling is
already Python, the standard library provides SQLite and the initial local HTTP
service without framework complexity, and Python is broadly available in agent
harness environments. Underwright and other TypeScript consumers integrate
through the versioned JSON/HTTP contract rather than sharing implementation
language.

Install the development checkout, then run the CLI:

```bash
python -m pip install -r requirements-dev.txt
metewright status --db /tmp/metewright.db
metewright ingest --db /tmp/metewright.db examples/observations/valid-quota-usage.json
metewright journal --db /tmp/metewright.db
metewright serve --db /tmp/metewright.db --host 127.0.0.1 --port 8780
```

The observation journal is append-only at the database layer, enforces
idempotency keys, validates observations against `metewright.observation.v1`,
and never stores credentials. Optional seat configuration uses
`metewright.config.v1`; see [`examples/config/basic.json`](examples/config/basic.json).

Storage is interface-based (`Store` ABC): SQLite is the default (`SqliteStore`),
and PostgreSQL is supported via `PgStore` (`pip install 'metewright[postgres]'`).
Select with config `store.backend` (`sqlite` or `postgres`) plus `store.db_path`/`store.dsn`;
`store.table_prefix` (default `metewright_`) namespaces all tables/indexes/triggers so
Metewright can coexist in a shared database (e.g. alongside Underwright) without collisions.
Validate the scaffold with:

```bash
python scripts/validate_service_scaffold.py
```

Collectors run beside each harness and emit sanitized observations. The initial
probe framework, fixture probe, Claude Code usage probe, Codex app-server
probe, GitHub Copilot probe, Muse usage probe, manual attestation, and security
rules are described in
[`docs/collector-framework.md`](docs/collector-framework.md). Validate them with:

```bash
python scripts/validate_collector.py
python scripts/validate_antigravity.py
python scripts/validate_status_probes.py
python scripts/validate_monitor.py
python scripts/validate_seat_editing.py
```

Codex CLI / ChatGPT subscription quota is read through the local
`codex app-server` JSON-RPC surface without copying credentials or reset-credit
details. See [`docs/codex-provider.md`](docs/codex-provider.md) and validate
with:

```bash
python scripts/validate_codex.py
```

GitHub Copilot subscription quota is read through the existing local GitHub
token and the non-generative `copilot_internal/user` endpoint without persisting
the token. See [`docs/copilot-provider.md`](docs/copilot-provider.md) and
validate with:

```bash
python scripts/validate_copilot.py
```

Antigravity (agy) subscription quota is read through the local `agy usage --json`
command (non-generative) and mapped by quota bucket/window. Validate with:

```bash
python scripts/validate_antigravity.py
python scripts/validate_status_probes.py
```

Muse Code subscription allowance is supported through a version-gated, non-generative
`muse usage --json` probe; see [`docs/muse-code-provider.md`](docs/muse-code-provider.md)
and validate it with:

```bash
python scripts/validate_muse.py
```

For an MVP "monitor my subscription quotas" workflow, configure seats/probes in
`~/.metewright/config.json` and run one command:

```bash
metewright collect --from-config --config ~/.metewright/config.json --db ~/.metewright/metewright.db
metewright status --config ~/.metewright/config.json --db ~/.metewright/metewright.db
# or one-shot collect + status:
metewright monitor --config ~/.metewright/config.json --db ~/.metewright/metewright.db
```

Configured probe options are allowlisted and secret-like keys are rejected.
Validate the config-driven monitoring flow with:

```bash
python scripts/validate_monitor.py
```

Every collected reading is appended to the journal, including repeated polls
whose source values are unchanged. Export the retained quota series for
time-series or correlation work with:

```bash
metewright history --config ~/.metewright/config.json --db ~/.metewright/metewright.db
metewright history --provider claude --seat primary --since 2026-12-01T00:00:00Z --db ~/.metewright/metewright.db
```

Each `metewright.history.v1` reading carries both `captured_at` (when the
collector stored it) and `observed_at` (when the provider reported it true),
plus the window label, usage facts, and provenance. Validate it with:

```bash
python scripts/validate_history.py
```

The service security baseline is enforced in
[`docs/security-privacy-baseline.md`](docs/security-privacy-baseline.md): local
loopback binding by default, explicit TLS/auth declarations for remote mode,
write credentials that are more restricted than read credentials, recursive
secret redaction before persistence, and operator-controlled journal rotation.
Validate it with:

```bash
python scripts/validate_security.py
```

## HTTP API

The core orchestrator-neutral API is implemented under `/v1`:

```http
GET  /v1/availability?provider=claude&seat=primary
POST /v1/observations
GET  /v1/forecast?horizon=24h
POST /v1/pick            # advisory pre-flight seat ranking
POST /v1/preflight       # deterministic typed-demand feasibility
```

Responses distinguish facts from inference, represent unknowns explicitly, and
label stale evidence as stale. The machine-readable contract is
[`schemas/http-api.openapi.json`](schemas/http-api.openapi.json); see
[`docs/http-api.md`](docs/http-api.md) for derivation, pick capability, caching,
and security semantics. Validate the v1 endpoints against fixture data with:

```bash
python scripts/validate_api.py
```

The MVP acceptance loop is reproducible end-to-end with the Claude Code probe:
collection → journal → derived snapshot → CLI and HTTP availability. The
operator runbook is [`docs/mvp-validation-runbook.md`](docs/mvp-validation-runbook.md);
the replayable validation command is:

```bash
python scripts/validate_mvp_e2e.py
```

## Underwright integration

Metewright is the capacity/quota evidence source; Underwright remains the orchestrator/launch gate. See [`docs/underwright-integration.md`](docs/underwright-integration.md) for the consumption path.

`metewright agents-status` takes an explicit required list of `harness@node` agents, maps each to a Metewright seat, and returns `metewright.agents-status.v1`:

- Canonical required-agent key: `harness@node` (Underwright dispatch/worker target). `provider` defaults to the harness, `seat` defaults to `default`, and `account` is optional.
- Per agent: `status` (`ready|constrained|exhausted|blocked|stale|unknown|missing`), `launchable`, `reasons[]`, freshness/provenance, `reset_at`, and every quota window.
- Conservative: missing/stale/conflicting evidence is never launchable; any exhausted window blocks (unless its reset already passed); `constrained` is launchable with a warning, matching Underwright's `quotaAllows` unless exhausted.

Required-list shape:

```json
{
  "required": [
    {
      "agent_id": "codex@dev-eastus2",
      "node": "dev-eastus2",
      "harness": "codex",
      "provider": "codex",
      "account": "work",
      "seat": "primary"
    }
  ]
}
```

```bash
metewright agents-status --required-file required.json --json
metewright agents-status --agent codex@dev-eastus2=codex/work/primary --strict
```

Also available as `POST /v1/agents/status` (body `{"required": [...]}`) and the MCP `agents_status` tool. Underwright should treat `launchable` as advisory capacity evidence and keep its existing node attestation/policy gate authoritative.

## Standalone dashboard

`metewright serve` also serves a dependency-free operational dashboard at `http://127.0.0.1:8780/`
(or `/dashboard`). The HTML/CSS/JavaScript is self-contained — no framework, build step, CDN, or added
dependency. To run the API + dashboard as a boot service, see
[`docs/serve-runbook.md`](docs/serve-runbook.md). Four views:

- **Fleet** — per-seat state with a leading color indicator, every reported quota window's reset
  countdown and fill percentage, provenance, freshness, burn-rate/predicted-exhaustion inference,
  state/exhaustion/trend filters, an exhaustion-risk ribbon, manual attestations
  (available/exhausted/disable), and an on-demand *Get current quotas* collection.
- **Timeline** — fleet snapshots reconstructed at every observation instant over 24h/72h/7d, scrubbed
  with a time slider and filterable by state.
- **Manage seats** — register seat identities (provider/account/seat + capabilities/plan JSON),
  bind probes, and disable/re-enable seats. Disabling stops collection while the seat stays
  visible as `disabled`; a registration that will not collect shows its `collection_note` reason.
- **Seat detail** — per-window usage-series charts with reset markers, editable capabilities/plan, the
  full observation history (facts summary + expandable raw JSON), and operator annotations.

See [`docs/dashboard.md`](docs/dashboard.md) and validate it with:

```bash
python scripts/validate_dashboard.py
```

## Adding seats and probes

- **Register a seat** (identity, capabilities, plan metadata): use the dashboard's *Manage seats* view or
  `PUT /v1/seats`. Registered seats appear in status/quotas/pick even before observations exist; the
  response's `collecting`/`collection_note` says whether the seat will actually collect (it needs probe
  bindings and must not be disabled). `DELETE /v1/seats/{provider}/{seat}` disables one — collection
  stops, history stays, and the seat remains visible as `disabled` — and `PUT` with `disabled: false`
  re-enables it.
- **Bind a probe** to a seat: use the *Probe bindings* panel in *Manage seats* — every seat gets a JSON
  editor for its `probes[]` array, validated client-side against `GET /v1/probes` and server-side against
  `metewright.config.v1`. `PUT /v1/config` persists to the config file atomically (with a `.bak`), refuses
  secret-like keys, and applies `seats`/`probes`/`capability_matrix`/`alerts`/`service.auth` immediately.
  A running `monitor`/`collect` reloads the config every cycle, so new bindings and disable/re-enable
  edits apply without restarting the collector; `store`/`ship`/`retention`/`service` bind changes still
  need a restart of the process that owns them. The same file (`~/.metewright/config.json`) stays
  hand-editable — a *raw config* editor in the same view covers the restart-gated sections, and a bad
  manual edit makes the collector keep its last valid document rather than stop.
- **Add a new provider type**: implement a `Probe` subclass in `metewright/probes.py` and register it in
  `metewright/agents.json`; see [`docs/collector-framework.md`](docs/collector-framework.md).

## Allocation leases

`POST /v1/pick` can optionally issue a short-lived lease with a stable `allocation_id`, preventing parallel
workers from overcommitting the same remaining quota. Leases expire automatically, can be released explicitly,
and accept actual consumption reports — including zero — so value can be joined externally as
outcome/consumption without Metewright owning orchestrator quality data. See
[`docs/allocation-leases.md`](docs/allocation-leases.md) and validate allocation behavior with:

```bash
python scripts/validate_allocation.py
```

## MCP tools

Agents can use the local MCP stdio surface directly:

```bash
metewright mcp --db ~/.metewright/metewright.db --config ~/.metewright/config.json
```

It exposes `quota_status`, `quota_forecast`, `agents_status`, `seat_series`, `fleet_snapshots`,
`register_seat`, `disable_seat`, `annotate_observation`, `report_quota_observation`,
`pick_capacity`, `current_quotas`, and `collect_now` as thin wrappers over the same store/service
logic as the HTTP API. The default transport is local stdio; `metewright mcp --http HOST:PORT`
serves streamable-HTTP for consumers that cannot spawn the process, guarded by the same read/write
bearer-token split as the HTTP API (write tools check the write scope at call time). Only trusted
agents should be configured on either transport because observation reporting is a write path.
See [`docs/mcp-tools.md`](docs/mcp-tools.md) and validate the real protocol surfaces with:

```bash
python scripts/validate_mcp.py
python scripts/validate_mcp_http.py
```

## Prediction

Deterministic first, no ML:

```text
remaining             = limit - used
burn_rate             = moving_average(last 6h)
predicted_exhaustion  = now + remaining / burn_rate
```

plus learned reset-window behavior and confidence levels. Predictions are
advisory and always labeled as inference.

## Reset-time extraction

Provider errors and CLI output often carry reset evidence only as text. Metewright's shared
`reset-text-extractor/v1` library parses machine timestamps, retry-after values, relative windows,
and zoned clock-time reset messages without guessing. Parsed values are labeled as inferred,
parsed-from-error evidence rather than official API facts; unparseable input returns `None`.
See [`docs/reset-time-extraction.md`](docs/reset-time-extraction.md) and validate the sanitized
real-world corpus with:

```bash
python scripts/validate_reset_times.py
```

## Validation metrics

The product measurement harness computes forecast accuracy by confidence tier, decision freshness,
reset-window utilization, and allocation calibration when lease/consumption exports exist. Replay input
uses `metewright.metrics-replay.v1`; output is `metewright.metrics.v1` and explicitly separates factual
input counts from derived metrics. Missing evidence is reported as `unmeasurable` with `value: null`,
never silently converted to zero. See [`docs/validation-metrics.md`](docs/validation-metrics.md) and
validate the harness with:

```bash
python scripts/validate_metrics.py
```

## Beyond quota: AI capacity management

Quota tracking is the entry point, not the ceiling. The broader problem
Metewright grows toward is **AI capacity management**: treating all the
scarce resources an agent fleet depends on as one inventory to measure,
predict, and allocate. That includes:

- **Subscription quota** — rolling windows, weekly/monthly budgets, credits
  and their expiration dates.
- **Provider rate limits** — per-minute/tokens-per-minute ceilings distinct
  from subscription windows.
- **Cost budgets** — metered API keys with dollar caps as a capacity class.
- **Concurrency** — how many parallel sessions a seat or key can sustain.
- **Local compute** — GPU/CPU headroom for local models as first-class capacity.
- **Capability fit** — which seats can do *this kind* of work (model tier,
  context size, tool access), so allocation optimizes fit, not just
  availability.

In that frame, Metewright's job generalizes from "is Claude's 5-hour window
usable?" to:

> Given this work, these seats, these constraints, and these predictions —
> what capacity should be allocated, when, and with what confidence?

The MVP deliberately scoped to subscription quota. The data model (facts +
inference + provenance + freshness) is designed so the other capacity classes
slot in as additional signal types — declared seat cost/billing and the
`local_compute` class already ship on that footing; rate limits, metered cost
budgets, and concurrency remain growth directions.

## Development

Install the development dependencies and run the same validation/lint checks as CI:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m compileall -q scripts
python -m compileall -q metewright
python -m pytest --cov --cov-report=term-missing -q
python scripts/validate_snapshot.py
python scripts/validate_observation.py
python scripts/validate_service_scaffold.py
python scripts/validate_collection_research.py
python scripts/validate_collector.py
python scripts/validate_monitor.py
python scripts/validate_codex.py
python scripts/validate_copilot.py
python scripts/validate_muse.py
python scripts/validate_security.py
python scripts/validate_api.py
python scripts/validate_prediction.py
python scripts/validate_capabilities.py
python scripts/validate_metrics.py
python scripts/validate_reset_times.py
python scripts/validate_mcp.py
python scripts/validate_allocation.py
python scripts/validate_dashboard.py
python scripts/validate_store_contract.py
python scripts/validate_adr_rubric.py
python scripts/validate_quotas_mvp.py
python scripts/validate_mvp_e2e.py
python scripts/validate_packaging.py
python scripts/validate_repo_hygiene.py
ruff check metewright scripts
ruff format --check metewright scripts
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the validation-script convention and
security expectations. Engineering principles and significant decisions are recorded
as ADRs in [`docs/adr/`](docs/adr/README.md) (TDD, >=85% automated coverage target,
DDD boundaries, ABC interfaces).

## Status

Early design / pre-alpha. See the
[issue tracker](https://github.com/underwright/metewright/issues) for the
initial work breakdown.

## License

Apache-2.0 — see [LICENSE](LICENSE).
