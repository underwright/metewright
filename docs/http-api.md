# Metewright HTTP API v1

The machine-readable contract is [`../schemas/http-api.openapi.json`](../schemas/http-api.openapi.json).
The v1 surface is intentionally small and orchestrator-neutral:

- `GET /v1/availability?provider=X&seat=Y` — derived current snapshot for one seat.
  `account` is optional when the provider/seat pair is unambiguous. The response wraps a
  `metewright.snapshot.v1` document with explicit freshness metadata.
- `POST /v1/observations` — validate, sanitize, and append one idempotency-keyed
  `metewright.observation.v1` document, including `credit_balance` manual/probe evidence.
- `GET /v1/status` — compact fleet rows used by the standalone dashboard, including derived
  state/reset, snapshot provenance, latest capacity-observation provenance, and freshness.
  Each seat also carries `windows`: the latest reading per quota window (its own `reset_at`,
  derived state, `fresh` flag), so multi-window seats never collapse to a single reset, plus
  `credits`: the latest reading per use-it-or-lose-it credit pool. Credit rows expose
  `expires_at`, `seconds_to_expiry`, `remaining`, derived `state`, and `expiry`
  (`pending`/`expired`/`unknown`). Credit `expires_at` is when capacity evaporates and is
  deliberately not copied into quota `reset_at`; expired-credit and reset-pending seats stay
  distinguishable, including through `availability.basis` (`credits_expired` or
  `credits_depleted`, both with `at: null`, versus `window_reset`). The
  seat-level `reset_at` is the earliest upcoming reset among the freshest, strongest evidence
  tier for the derived state — deterministic, not iteration-order-dependent.
  Registry-disabled seats remain in this inventory with `state: disabled`,
  `disabled: true`, declared `seat-registry` provenance, and
  `availability.basis: operator_disabled`; they do not disappear silently.
  `fleet.cost` rolls up declared `plan.billing` metadata for non-disabled seats:
  `seats_priced`, `monthlyized` (per-currency monthly-equivalent spend;
  `weekly` × 52/12, `annual` / 12, `monthly` as-is; `one_time`/`free` excluded),
  and `next_billing_events` (upcoming `renews_at` sorted soonest-first, max 10).
  It is arithmetic over declared plan data, not observed evidence.
  The response also carries canonical `resource_pools` (and
  `fleet.resource_pool_count`): portfolio-resolved pool derivations with opaque
  resource keys, resolution status/reason, contributing legacy identities and
  observer harness/host dimensions, per-window constraints, strict scope, and
  count-once accounting. Harness/host never create additional pools;
  unresolved/ambiguous/conflicting mappings are `strict_scope: unknown` and
  state `unknown`, never silently merged. See `docs/resource-identity.md`.
- `POST /v1/agents/status` — Underwright-facing readiness for an explicit required list of
  `harness@node` agents mapped to `(provider, account, seat)`. Returns `metewright.agents-status.v1`
  with per-agent status, `launchable`, reasons, freshness/provenance, reset, and every quota window.
  Missing/stale/conflicting/exhausted evidence is explicit and non-launchable.
- `GET /v1/calibration` — the configured forecast calibration artifact
  (`metewright.calibration.v1`): measured prediction error by horizon and
  provider, pinned to the forecast model version, plus the configured
  `floor_mape` (404 `calibration_unavailable` when unconfigured — see
  `docs/forecast-calibration.md`). When configured, forecast inference also
  carries `advisory_only` + a per-seat `calibration` verdict.
- `GET /v1/forecast?horizon=24h&window=6h` — facts and `deterministic-burn-rate/v1` inference separated for every
  configured/observed seat, including reset/projected-exhaustion timeline events and burn-rate-per-hour inference.
  Credit pools add factual `credit_expiry` timeline events and advisory `inference.credit_evaporation`
  entries: `days_to_expiry`, `burn_rate_per_day`, `projected_spend`, `projected_evaporation`,
  assumptions, warning, and status. Missing expiry stays `unknown_expiry`; rollover or renewal
  is never inferred. Top-level `facts.fresh` reports fresh **quota** evidence only — it answers
  "is there fresh evidence to forecast burn from"; each `facts.credits[]` row carries its own
  `fresh` flag, so credit evidence never makes stale quota evidence look fresh.
  `window` (default `6h`, same duration syntax as `horizon`, ≤30d) sets the lookback window the burn trend is
  computed over; each seat's inference echoes the applied `window_seconds`. Shorter windows react faster to
  recent usage but need denser evidence — too-narrow windows return no projection rather than a fabricated one.
  Each seat's facts include `rate_limit` (`status`, `remaining_ratio`, `reset_at`, `windows`); an at-ceiling
  rate window inside the horizon adds a `rate_limit_window_reset` timeline event and an assumption noting the
  seat is rate-limited (not quota-exhausted).
- `GET /v1/metrics` — derived validation metrics (`metewright.metrics.v1`) computed from the
  live store: forecast accuracy by confidence, decision freshness, reset-window utilization,
  and allocation calibration. Metrics without sufficient evidence report
  `status: unmeasurable` with a reason — never fabricated zeros. Equivalent to
  `metewright metrics --db` over HTTP; see `validation-metrics.md`. Cost scales
  with journal size on the first read after startup; repeat reads reuse the
  decoded-payload cache (below).
- `POST /v1/pick` — advisory pre-flight allocation. Candidates are ranked from configured
  capability metadata, current state, freshness, topology, active lease reservations, and estimated
  cost fit. Without `lease`, the response is advisory only. With `lease`, the request is a write
  operation that attempts to issue a short-lived capacity lease carrying a stable `allocation_id`.
  Each candidate's facts carry `rate_limit` (`status` `at_ceiling`/`headroom`/`stale`/`unknown`,
  `remaining_ratio`, `reset_at`, per-window detail) and inference reasons include `rate_limit_<status>`.
  A seat at an RPM/TPM ceiling derives `constrained` and takes an additional score penalty, so it ranks
  below an otherwise-equal seat with rate headroom. Stale/absent rate evidence is score-neutral — never
  counted as headroom.
- `POST /v1/preflight` — deterministic typed-demand feasibility (`metewright.preflight.v1`).
  The request embeds a `metewright.demand.v1` document and mode (`strict` default or `advisory`).
  The response returns `AVAILABLE`/`CONSTRAINED`/`WAIT_CAPACITY`/`UNKNOWN`/`DISABLED`/`INELIGIBLE`
  with deterministic `decision_id`, `preflight-policy-v1`, machine-readable reason codes, canonical
  resource refs, evidence refs, and per-window headroom arithmetic. It is read-only and never issues
  a lease. CLI exit codes and examples are in [`preflight.md`](preflight.md); validate with
  `python scripts/validate_preflight.py`.
- `GET /v1/allocations/{allocation_id}` — query lease facts and consumption attribution by allocation ID.
- `POST /v1/allocations/{allocation_id}/release` — idempotently release an active lease.
- `POST /v1/allocations/{allocation_id}/consumption` — append actual incremental consumption, including zero.
- `POST /v1/allocations/{allocation_id}/fit` — journal an orchestrator-reported fit/outcome signal
  (`capability_signal`, foreign provenance) for the allocation's seat; it nudges pick ranking only (gh-158).
- `GET /v1/seats` — enumerate configured + observed seat identities with current state,
  per-window `windows`, freshness, `disabled`, and `latest_observed_at` (schema
  `metewright.seats.v1`). Like `/v1/status`, this inventory keeps registry-disabled
  seats visible as `disabled`; forecast and pick remain active-capacity surfaces and exclude them.
- `GET /v1/seats/{provider}/{seat}/series` — one usage series per quota window
  (`metewright.series.v1`). Query params: `account`, `window` (filter to one series),
  `from`/`to` (ISO-8601 bounds on `observed_at`), `bucket` (downsample interval like
  `15m`, `1h`, `PT6H`; last point per bucket wins). Raw journal points carry
  `source: "journal"`; when `from` precedes the oldest raw reading for the identity,
  daily `observation_rollups` rows fill the gap as `source: "rollup"` series so
  long-range queries do not silently truncate. Unknown identities return 404;
  malformed ranges return 400.
- `GET /v1/snapshots` — point-in-time fleet reconstruction. `?at=<instant>` returns the
  fleet state reconstructed from freshest-prior evidence at that instant
  (`metewright.fleet-snapshot.v1`); `?from=&to=` returns the fleet evaluated at every
  distinct observation instant in the range, downsampled to 240 evenly spaced instants
  (`metewright.fleet-snapshots.v1`). `at` cannot be combined with `from`/`to`.
- `GET /v1/history` — raw observation export with the same filters as
  `metewright history`: `provider`, `account`, `seat`, `signal` (type; `type` is an
  accepted alias), `from`, `to` (`metewright.history.v1`). Readings carry an
  `annotations` list of operator notes.
- `PUT /v1/seats` — register/update a seat in the mutable `metewright_seats`
  registry (write-gated). Body: `{provider, account?, seat, capabilities?, plan?,
  disabled?}`. `plan` is freeform non-secret metadata; when it carries a
  `billing` object the fields are validated: `amount` (non-negative number per
  period), `currency` (ISO-4217), `period` (`weekly`/`monthly`/`annual`/
  `one_time`/`free`), `renews_at` (ISO-8601 next billing event), `seat_count`
  (positive int, seats covered). Registry seats union with `config.json` seats across
  status/seats/pick/forecast; registry fields win per key. 201 created / 200
  updated; the seat accepts observations immediately and survives restarts.
  The source-of-truth split is deliberate: probe bindings live in `config.json`,
  while mutable capabilities/plan/lifecycle overrides live in the registry and
  win per key. `source` on read models (`config`, `registry`, or
  `config+registry`) makes that overlay visible rather than silently diverging.
  Collection itself still comes from probe bindings in `config.json`: the
  response includes `collecting` plus a human-readable `collection_note` so an
  unbound registration cannot look like an active collector. An explicit
  `disabled: true` filters the seat out of subsequent collection cycles while
  keeping it visible as `disabled` in `/v1/status` and `/v1/seats`;
  `disabled: false` re-enables it. Omitting `disabled` leaves the current
  registry state unchanged.
- `GET /v1/seats/{provider}/{seat}?account=` — seat detail: merged
  config+registry fields (`capabilities`, `plan`, `disabled`, `source`,
  `registered_at`, `updated_at`).
- `DELETE /v1/seats/{provider}/{seat}?account=` — decommission (write-gated).
  A registry-only seat with zero observations is hard-deleted; anything else
  (journal history or config-defined) is soft-disabled — `/v1/status` and
  `/v1/seats` keep it visible with `state: disabled` and `disabled: true`,
  while forecast/pick exclude it as active capacity and `/v1/history` plus
  series stay queryable. The collector observes the registry flag and stops
  probing that seat on a subsequent cycle. `config.json` remains the boot
  source and is never rewritten by this route.
- `POST /v1/observations/annotate` — attach an operator note to an existing
  `observation_id` (write-gated); unknown ids return 404. Notes appear on
  `/v1/history` readings.
- `PUT /v1/portfolio/members` / `PUT /v1/portfolio/entitlements` — write-gated
  developer-portfolio registry upserts (gh-195). Entitlements carry owner,
  provider/account/seat identity, plan/scope/model-harness mappings, collection
  source, windows, renewal/declared cost, resource-pool mappings, collector
  registrations, and consent/sharing policy. Entitlement records never contain
  provider credentials, session tokens, cookies, or provider authorization
  material; credential-like keys are rejected recursively with 422. Duplicate
  seat enrollment returns 409.
- `GET /v1/entitlements` and `GET /v1/entitlements/{entitlement_id}` — read-gated,
  caller-scoped portfolio reads. `X-Metewright-Tenant` and `X-Metewright-Member`
  are trusted-proxy/local-operator principal assertions (defaulting to the implicit
  single-user `default` portfolio), not credentials. Private records owned by
  another member are omitted from lists and return the same 404 as absent records.
- `POST /v1/entitlements/{entitlement_id}/revoke` — write-gated consent/sharing
  revocation; the state transition is journaled in the portfolio audit log.
- `GET /v1/portfolio/members` — read-gated member inventory for the caller tenant.
- `GET /v1/portfolio/events` — portfolio audit journal. It requires write-scope
  authorization because events can reveal private entitlement existence. See
  `docs/portfolio-registry.md`.
- `POST /v1/catalog/import` — write-gated offline import of a pinned
  `metewright.model-catalog-import.v1` snapshot (gh-203). Imports are immutable
  and content-addressed; duplicate imports return 200, new snapshots 201.
- `GET /v1/catalog/snapshots` — read-gated retained catalog snapshot inventory.
- `GET /v1/catalog/candidates?snapshot=current|ID&provider=&harness=` —
  read-gated overlaid candidate list. Responses carry per-field provenance,
  pricing summaries where unknown means `status: unknown`/`value: null`, retired
  rows with `offerable: false`, tenant/org overrides, and portfolio-evidence
  accessibility (`accessible`/`not-accessible`/`unknown`). Public catalog facts
  alone never imply access.
- `POST /v1/catalog/overrides` — write-gated append-versioned tenant/org overlay.
  Overrides are never overwritten by public refreshes; overridden rows preserve
  `public_value`/`public_provenance` for audit.
- `GET /v1/catalog/diff?from=N&to=M` — read-gated raw public-catalog diff/export
  between retained snapshots. See `docs/model-catalog.md`.
- `GET /v1/quotas` — current per-seat quota windows and derived state from
  journaled evidence (`metewright.quotas.v1`). Rows are the same
  display-oriented lines `metewright quotas` prints; the embedded `status`
  document carries structured per-seat detail. Read-gated; this reads the
  journal and never runs probes. Rows carry `type`: `quota` rows use
  `reset_at` and have `expires_at: "-"`, while `credit` rows use
  `expires_at` and keep `reset_at: "-"` so expiry is never mistaken for
  quota recovery. Rate-limit (RPM/TPM) windows appear as extra rows with
  `kind: "rate_limit"`, a `rate · <unit>/<duration>` window label,
  `remaining/limit` in `quota`, and `rate_status`
  (`at_ceiling`/`headroom`/`reset_passed`/`stale`/`unknown`); each seat in
  the embedded `status` document carries the same `rate_limit` summary.
- `POST /v1/collect` — run the configured probe cycle on demand (write-gated;
  collecting invokes provider binaries, the same side effect as
  `metewright collect`). Synchronous: the request blocks until the cycle
  finishes (bounded by each probe's configured `timeout`). Optional body
  `{"probe": "<name>"}` narrows the cycle to one configured probe. Returns
  `metewright.collect.v1` with per-probe `collections` outcomes plus the
  refreshed `quotas` document. Unknown probe names and configs with no
  probes return 400.
- `GET /v1/config` — read-side view of the operator config file
  (`metewright.config-document.v1`): `path`, `exists`, `writable`, the raw
  on-disk `config` document (never the `capability_matrix`-merged runtime
  copy), and `error` when the file is unparseable, invalid, or contains a
  secret-like key — such files are never served. Read-gated.
- `PUT /v1/config` — replace the operator config file (write-gated). The body
  is a `metewright.config.v1` document validated exactly like `load_config`:
  unknown probe names, non-allowlisted probe options, and secret-like keys are
  rejected with 422 and the file is left untouched. On success the previous
  file is backed up to `<name>.bak`, the new file lands via atomic
  temp+rename, and the running server's in-memory config is updated so
  `seats`/`probes`/`capability_matrix`/`alerts`/`service.auth` apply
  immediately. The response (`metewright.config-update.v1`) lists
  `restart_required_for`: `store`, `ship`, `retention`, and the
  bind/security `service.*` fields, which are only read at startup.
- `GET /v1/probes` — the probe manifest (`metewright.probes.v1`): name,
  provider, harness, the allowlisted `option_keys` per probe (common keys
  merged with per-probe keys), and the source-trust labels `support_class`,
  `verified_at`, plus a compact `support` object (`strict-capable`,
  `advisory-only`, or `display-only`). Read-gated; the dashboard uses it to
  validate probe names before `PUT /v1/config`. See `docs/source-trust.md`.

## Facts, inference, freshness, and unknowns

Availability keeps factual observations in the snapshot signals and marks derived unknown state
with `inferred` provenance. Forecast and pick responses use separate `facts` and `inference`
objects. Timeline events carry `type: fact` or `type: inference`.

Stale observations remain visible as stale evidence but do not support fresh current-state
derivation. `freshness.fresh`, `freshness.stale`, evidence age, and evidence count are explicit;
callers must not treat stale snapshots as fresh merely because the HTTP request succeeded.
Source trust is explicit as well: snapshot signals carry their matrix decision class, and
`snapshot.strict_evidence` refuses advisory-only, display-only, stale, conflicting, manual,
inferred, foreign, or unregistered evidence for strict use. An adapter-failure collector-health
row invalidates older same-source affirmative evidence immediately; health success alone does
not resurrect it, and absent fresh post-failure evidence the source is named in
`snapshot.degraded_sources`. See `docs/source-trust.md`.

## Capability metadata for pick

Seat config may declare non-secret capability metadata directly or inherit it from a data-driven
`capability_matrix` keyed by provider and `model_family`:

```json
{
  "provider": "claude",
  "account": "work",
  "seat": "primary",
  "capabilities": {
    "context_tokens": 200000,
    "model_tier": "heavy",
    "features": ["vision", "tools"]
  }
}
```

The example matrix covers Claude `sonnet`/`opus` and Codex `gpt` families. `model_tier` is ordered `light < medium < heavy`. A pick requirement excludes seats below the
required context size or tier and seats missing required features. Cost fit is evaluated only
when fresh metered-capacity evidence uses the same unit as `estimated_cost`; otherwise it is explicit unknown.
A `cost_budget` seat (metered key, gh-155) participates in the same `cost_fit`: with
`estimated_cost: {"amount": 5, "unit": "usd"}` its remaining budget (`cap - spent`, minus quantified
lease reservations) is compared to `amount` (currency match is case-insensitive). When a seat carries
both a percent quota and a dollar budget, the reading in the requested unit is used.
`facts.capacity_signal` names which signal type supplied `remaining_capacity`. Budget readings are normalized
to `used = spent` / `limit = cap` in status windows, `/v1/quotas`, and seat series; raw `spent`/`cap` facts remain
on the underlying signals.

## Topology constraints for pick

A seat is a logical `(provider, account, seat)` identity, but it may be consumable from more
than one node while a node may host more than one seat. Callers that dispatch on a specific
node can pass `constraints.nodes` with the node labels they can use:

```json
{ "constraints": { "nodes": ["node-a", "node-b"] } }
```

When `nodes` is present, a candidate is eligible only if the seat's derived snapshot topology
attests it on at least one requested node. Seats with no matching attestation are excluded with
reason `topology_node_not_attested`; absence of topology evidence is never treated as
availability. Candidate `facts.topology_nodes` lists the attested node labels so callers can see
what the decision was based on. Omitting `nodes` preserves the previous, topology-agnostic
behavior. Node labels are observer metadata, not capacity identity, and never include hostnames,
credential paths, or secrets.

## Local-compute requirements for pick

`requirements.min_vram_bytes` / `requirements.min_mem_bytes` (positive integers) gate
node-bound local-model seats on their latest fresh `local_compute` signal. They
combine with `constraints.nodes`: only a signal observed on a requested node counts.
Missing, stale, or null evidence excludes the seat. See [`local-compute.md`](local-compute.md).

## Allocation leases

Lease-requested picks are write operations. Active lease reservations are included in cost-fit decisions so
parallel workers do not overcommit the same remaining capacity. Expired leases stop reserving capacity
automatically. Consumption reports are incremental factual capacity attribution keyed only by `allocation_id`;
task quality and outcome attribution remain the orchestrator's job. The join contract and examples are in
[`allocation-leases.md`](allocation-leases.md); the orchestrator-neutral consumer lifecycle and reference client are in
[`consumer-integration.md`](consumer-integration.md). Validate them with `python scripts/validate_allocation.py` and
`python scripts/validate_second_consumer.py`.

## Outcome-refined capability fit (foreign provenance)

Metewright never evaluates quality. Orchestrators that do can report what they saw back against the
allocation that ran the work:

```http
POST /v1/allocations/{allocation_id}/fit
{"orchestrator": "omnigent@prod", "outcome": "success", "task_class": "refactor-L", "model": "claude-sonnet"}
```

Fields: `orchestrator` (required, non-secret id), `outcome` (`success` | `partial` | `failure`), optional `fit`
(0–1; defaults from outcome as 1 / 0.5 / 0), `task_class`, `model`, `note`, `observed_at`, and `ttl_seconds`
(default 7 days, max 90 days). Write auth applies, as for consumption. The report is journaled as a
`capability_signal` observation for the allocation's seat with `provenance.kind = "inferred"` and
`provenance.source = "orchestrator:<id>"`; `observer` is null so a fit report never attests topology. Identical
re-posts are idempotent (`200`, `status: duplicate`). Unknown allocations are `404`; malformed reports `422`.

How it is used:

- **Declared capabilities stay the hard gate.** `requirements` exclusions are computed from declared
  `seats[].capabilities` exactly as before; a high-fit seat that fails a requirement is still excluded.
- **Fit adjusts ranking only.** Among eligible candidates, the mean `fit` of fresh signals adds
  `0.2 × (fit − 0.5)` to the score (±0.1 max, absent = 0). That is smaller than the gap between seat states, so
  fit reorders peers but cannot lift a constrained seat over an available one. Each candidate carries
  `inference.reported_fit` (model `foreign-fit-mean/v1`, `provenance.kind = "foreign"`, sources, score,
  `rank_adjustment`, `sample_count`, `stale_count`) and a `reported_fit_positive|negative` reason. It is never
  placed under `facts`.
- **Freshness.** A signal past its `stale_after` (or dated beyond clock-skew tolerance in the future) is counted
  in `stale_count` and contributes nothing to `fit_score` or ranking. Retention pruning treats fit signals like
  any other observation.
- **Seat detail.** `GET /v1/seats/{provider}/{seat}` adds `declared_capabilities` (`type: fact`,
  `provenance.kind: declared`) and `reported_fit` (`type: inference`, `provenance.kind: foreign`, with the latest
  five fresh signals and their per-signal provenance) as separate blocks.

Validate with `python scripts/validate_capability_fit.py`.

### Session ceilings (concurrency class)

Every pick candidate's `facts` include `session_headroom`, `session_limit`,
`session_active` (all null when concurrency is unknown) and `quota_state`. A
seat at its session ceiling derives `constrained`, so a plain pick ranks it
lower. A lease-requested pick excludes it with reason
`session_ceiling_reached`. When scores tie, confirmed headroom ranks above
unknown concurrency. `/v1/status` seats and `/v1/availability` snapshots carry
`quota_state`, `constraint` (`"concurrency"` or null) and a `concurrency`
block, so a full session ceiling and quota exhaustion stay distinguishable.
See [`observation-contract.md`](observation-contract.md#concurrency-capacity-class-parallel-session-ceilings)
and validate with `python scripts/validate_concurrency_class.py`.

## Prediction semantics

`deterministic-burn-rate/v1` uses only positive usage deltas inside a moving lookback window (six hours by
default; the `/v1/forecast` `window` query parameter widens or narrows it). It requires at
least three observations and two positive burn segments, weights segment rates by elapsed time, and derives
confidence from observation density plus burn-rate variance. Sparse, stale, reset-boundary, or otherwise
insufficient history produces no exhaustion prediction rather than a fabricated one. Reset cadence is learned
only when repeated reset timestamps converge consistently. Validate these rules with
`python scripts/validate_prediction.py`.

`cost_budget` series use the same math with `spent`/`cap` in place of `used`/`limit`: the forecast's
`facts.usage.signal_type` is `cost_budget` and its timeline carries `projected_budget_exhaustion`
(time-to-cap) and `budget_period_reset`. Validate with `python scripts/validate_cost_budget.py`.

Credit evaporation inference is separate from quota burn. It uses balance decreases within readings that share
the same `expires_at` grant, requires two points before estimating burn, projects spend only until expiry, and
reports unspent balance projected to evaporate. Missing `expires_at` is `unknown_expiry`; it is never treated
as rollover. Validate with `python scripts/validate_credit_expiry.py`.

## Concurrency and read scaling

The service runs a thread-per-connection HTTP server: one slow endpoint — a
metrics computation or history export over a large journal — never blocks the
others. Store access is serialized inside the store implementations at method
(transaction) granularity, so concurrent requests stay correct under the
threaded surface; large journal reads fetch under the store lock but decode
payloads outside it, so readers do not queue behind another request's parsing.

Because journal rows are immutable (the observations table enforces append-only
with a no-update trigger), decoded payloads are cached by sequence in the
store. First reads after startup decode; repeat reads of unchanged rows do not.
Memory scales with the live journal and is reclaimed by `metewright prune` —
the same retention discipline that bounds the journal bounds the cache.

Derivation follows the same discipline one layer up (gh-172): each seat's rows
are annotated once into a shared scan — parsed timestamps, capacity keys,
burn-rate series grouping, observer topology, reset-time sets — instead of
being re-walked by every consumer per request. The scan extends incrementally
as new rows arrive and is verified per request against the store's immutable
rows, so stale scans can never be served: any mismatch (prune, backfilled
inserts, cache rebuild) falls back to a full rescan. The derived documents are
byte-identical to pre-consolidation output for a fixed journal+clock, pinned
by validator golden digests. Validate latency and concurrency with:

```bash
python scripts/validate_metrics_scaling.py  # metrics latency + concurrency (gh-171)
python scripts/validate_status_scaling.py   # status latency on production shape (gh-172)
```

## Security and caching

The endpoints use the bearer-auth rules in `docs/security-privacy-baseline.md` whenever service
auth is configured. The credential may be presented three ways, in precedence order:
`Authorization: Bearer <token>` header, a `?token=` or `?access_token=` query parameter, or the
`metewright_token` cookie (set by the dashboard's "Use token" button; `SameSite=Lax`, one year).
`POST /v1/observations`, `POST /v1/collect`, portfolio registry/catalog mutations and revocations, lease-requested picks, allocation release, and consumption reports require write
authorization; portfolio audit events also require write authorization even though they are read with GET. Reads, non-mutating `POST /v1/pick`, and read-only `POST /v1/preflight` require read or write authorization when
`service.auth.read_env` is configured, and are unauthenticated otherwise. Availability responses are private and cacheable only inside
the evidence freshness window; mutation, pick, and preflight responses are not cacheable.

Validate the executable contract and fixture behavior with:

```bash
python scripts/validate_api.py
python scripts/validate_credit_expiry.py # credit expiry/evaporation (gh-154)
python scripts/validate_series_api.py   # series/snapshots/history/seats (gh-110)
python scripts/validate_seat_crud.py    # seat registry CRUD + annotations (gh-111)
python scripts/validate_portfolio_registry.py # portfolio registry/scoped reads (gh-195)
python scripts/validate_preflight.py     # deterministic preflight contract (gh-201)
python scripts/validate_model_catalog.py  # versioned model catalog/overlays (gh-203)
```
