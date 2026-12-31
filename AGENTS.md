# AGENTS.md — using Metewright

Metewright measures, predicts, and allocates AI-subscription seat capacity. It
collects quota observations from per-provider probes, journals them append-only,
derives per-seat availability (`available` / `exhausted` / `expired` /
`disabled` / `unknown`), and answers fleet questions through three surfaces:
a **CLI**, a local **HTTP `/v1` API + dashboard**, and **MCP tools**. Facts are
labeled as facts; predictions and picks are advisory inference; stale or absent
evidence stays visible as such — it is never converted into fabricated
availability.

## Defaults

- Journal DB: `~/.metewright/metewright.db` (`--db` or `store.db_path`)
- Config: `~/.metewright/config.json` (`--config` or `$MW_CONFIG`; a missing
  file is an empty config). `metewright init` writes a starter.
- HTTP service: `http://127.0.0.1:8780/` (loopback only; non-loopback binds
  require `service.allow_remote` + TLS proxy + auth — see
  `docs/security-privacy-baseline.md`)
- Dev checkout CLI: `.venv/bin/metewright`; operator install: pipx
  (`docs/operator-quickstart.md`)

## Feature map: CLI / HTTP / MCP

| Task | CLI | HTTP | MCP tool |
| --- | --- | --- | --- |
| Fleet status | `metewright status` | `GET /v1/status` | `quota_status()` |
| One seat's availability | `metewright availability --provider P --seat S [--account A]` | `GET /v1/availability?provider=&seat=` | `quota_status(provider, seat, account?)` |
| List probes/providers + discovery/source-trust labels | `metewright probes` | `GET /v1/probes` | — |
| Current quota windows | `metewright quotas` | `GET /v1/quotas` | `current_quotas()` |
| Collect on demand | `metewright collect`, `metewright monitor` | `POST /v1/collect` (write) | `collect_now(probe?)` |
| Seat-state transition alerts | config `alerts` block (opt-in; `sinks`, `webhook`, `transitions`, `cooldown_seconds`) — fires on `expired`/`exhausted`/`disabled` and `recovered` (alert state → `available` or `constrained`); see `docs/alerts.md` | emissions journaled as `alert_emit` → `GET /v1/history`, shipped fleets included | — |
| Forecast burn / time-to-exhaustion + credit evaporation | `metewright forecast` | `GET /v1/forecast?horizon=24h` | `quota_forecast(horizon)` |
| Success metrics (accuracy, freshness, utilization, calibration) | `metewright metrics [--db|--replay]` | `GET /v1/metrics` | — |
| Usage history / series | `metewright history` | `GET /v1/history`, `GET /v1/seats/{p}/{s}/series` | `seat_series(...)` |
| Point-in-time fleet snapshots | — | `GET /v1/snapshots?at=` | `fleet_snapshots(...)` |
| Register/update a seat | edit config `seats[]` | `PUT /v1/seats`, `GET /v1/seats/{p}/{s}` | `register_seat(...)` |
| Portfolio registry (members, entitlements, pools, consent) | — | `PUT /v1/portfolio/members`, `PUT /v1/portfolio/entitlements`, `GET /v1/entitlements`, revocation/audit routes | — |
| Model/provider/harness catalog | `metewright catalog import/list/override/diff` | `POST /v1/catalog/import`, `GET /v1/catalog/candidates`, `POST /v1/catalog/overrides`, snapshot/diff routes | — |
| Cost/billing metadata (declared) | `seats[].plan.billing` = `amount`/`currency`/`period`/`renews_at`/`seat_count` | `plan.billing` via `PUT /v1/seats`; rollup at `GET /v1/status` → `fleet.cost` (monthlyized + next billing events) | `register_seat(..., plan={...})` |
| Disable/decommission a seat | — | `DELETE /v1/seats/{p}/{s}` (write) | `disable_seat(...)` |
| Metered dollar-cap capacity (`cost_budget`) | `metewright attest-budget --spent --cap --currency --reset-at` | `POST /v1/observations`; drives derive, `GET /v1/quotas`, seat series, `POST /v1/pick` `estimated_cost` in `usd`, and `GET /v1/forecast` | `report_quota_observation(...)` |
| Manual attestation (seat state or credit balance) | `metewright attest` | `POST /v1/observations` | `report_quota_observation(...)` |
| Annotate an observation | — | `POST /v1/observations/annotate` | `annotate_observation(...)` |
| Advisory pre-flight seat pick | `metewright pick [--providers a,b] [--workload design|build|validate|review] [--model-tier T] [--json]`; `--command` prints the picked seat's `partyline.command + unrestricted_args` launch string | `POST /v1/pick` | `pick_capacity(...)` |
| Deterministic typed-demand preflight | `metewright preflight --demand demand.json [--mode strict|advisory] [--json]` | `POST /v1/preflight` | — |
| Allocation leases | — | `GET /v1/allocations/{id}`, `POST .../release`, `POST .../consumption` | — |
| Report orchestrator fit/outcome (foreign provenance; ranking only) | — | `POST /v1/allocations/{id}/fit`; surfaced in `/v1/pick` `inference.reported_fit` and `GET /v1/seats/{p}/{s}` `reported_fit` | — |
| Launch readiness (`harness@node` list) | `metewright agents-status` | `POST /v1/agents/status` | `agents_status(required)` |
| Read/replace operator config | edit file | `GET /v1/config`, `PUT /v1/config` (write) | — |
| Ship journal to central endpoint | `metewright ship` | — | — |
| Functional canary | `metewright canary` | — | — |
| Retention / journal export | `metewright prune`, `metewright journal` | — | — |

## Common recipes

```sh
# Is seat X usable right now?
metewright availability --provider claude --seat primary

# What providers/probes exist, and are they discoverable on this host?
metewright probes            # JSON: name, cost_class, support_class, verified_at, discovery

# Whole fleet at a glance, and current quota windows
metewright status
metewright quotas            # also triggers a collect cycle

# Refresh evidence then read it back
metewright collect
curl -s http://127.0.0.1:8780/v1/quotas | python -m json.tool

# Human override (e.g. provider says seat is fine but evidence is stale)
metewright attest --provider claude --seat primary --state available \
  --reason "operator verified in-app"
```

Dashboard: `http://127.0.0.1:8780/` — Fleet, Timeline, Manage seats, Seat
detail views (`docs/dashboard.md`).

## MCP

`metewright mcp` speaks stdio for local clients; `metewright mcp --http
HOST:PORT` serves streamable-HTTP. Tools are thin wrappers over the same
store/service logic as the API — `docs/mcp-tools.md` for the full surface and
auth split (read vs write bearer tokens via `service.auth.read_env` /
`write_env`).

## Running as a service

- `metewright-serve.service` — the API + dashboard at boot:
  `scripts/install-serve-service.sh`, runbook in `docs/serve-runbook.md`,
  validate with `scripts/validate_serve_service.sh`.
- `metewright-collector.service` — unattended `metewright monitor`:
  `scripts/install-service.sh`, runbook in `docs/operations.md`.

## Deeper docs (docs/)

| File | Covers |
| --- | --- |
| `prd.md` | product requirements, scope/non-scope |
| `competitive-analysis-and-roadmap.md` | competitive landscape, product vision, prioritized roadmap (Dec 2026 strategy paper) |
| `operator-quickstart.md` | install/upgrade/configure, support boundary |
| `observation-contract.md` | `metewright.observation.v1` schema + journal semantics |
| `http-api.md` | every `/v1` route, auth, caching, error envelope |
| `dashboard.md` | dashboard views and behavior |
| `mcp-tools.md` | MCP tools, transports, auth |
| `collector-framework.md` | probe contract, `agents.json` manifest, adding probes |
| `source-trust.md` | per-probe decision classes, freshness/reconciliation, adapter degradation, Copilot authorization note |
| `portfolio-registry.md` | tenant/member entitlement registry, scoped reads, consent/revocation, migration, validator |
| `resource-identity.md` | canonical resource/pool resolution, observer-vs-pool identity, unknown-scope behavior, validator |
| `model-catalog.md` | versioned catalog snapshots, field provenance, tenant overrides, entitlement accessibility overlay, validator |
| `quota-collection-research.md` | why the probe set looks the way it does |
| `codex-provider.md`, `copilot-provider.md`, `muse-code-provider.md` | provider-specific probe notes |
| `alerts.md` | seat-state transition alerts: classes, config, sinks, payload, retry |
| `local-compute.md` | `local_compute` signal, node-bound local-model seats, `min_vram_bytes` pick |
| `allocation-leases.md` | pick/lease lifecycle + consumption attribution |
| `preflight.md` | deterministic typed-demand preflight, outcomes, reason codes, CLI exits |
| `consumer-integration.md` | orchestrator-neutral consumer contract (pick → lease → consumption/fit → release); reference client `examples/consumers/` |
| `consumer-conformance.md` | conformance kit (`python -m metewright.conformance`): ten contract clauses, adapter seam, report format; validator `scripts/validate/consumer_conformance.py` |
| `validation-metrics.md` | derivation/prediction validation methodology |
| `reset-time-extraction.md` | quota-window reset parsing |
| `security-privacy-baseline.md` | loopback default, auth split, sanitization |
| `operations.md` | collector service (monitor) as systemd unit |
| `serve-runbook.md` | API + dashboard as boot service |
| `mvp-validation-runbook.md` | end-to-end validation runbook |
| `underwright-integration.md` | how Underwright consumes the fleet surface |
| `pr-review-rubric.md`, `adr/` | review rubric + architecture decisions |

Every feature doc names its validator; the general pattern is
`python scripts/validate_<feature>.py`.
