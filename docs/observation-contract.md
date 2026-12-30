# Observation contract

Metewright separates **observations** from **snapshots**:

- An observation is one factual or attested signal emitted by a probe,
  official API reader, failure classifier, or operator.
- A snapshot is derived current state assembled from retained observations.

Observations are immutable inputs. They must not carry credentials, raw
secret-bearing output, account access tokens, cookies, or user prompt/content.
A short sanitized failure excerpt may be carried only as `redacted_excerpt`.

## Envelope invariants

Every v1 observation must include:

- `observation_id`: unique emitter-side identifier.
- `idempotency_key`: stable key so safe retries do not duplicate effects.
- `identity.provider/account/seat`: legacy capacity binding identity; account
  may be null, never a credential identifier.
- `identity.resource` (optional): opaque portfolio resource hints
  (`tenant_id`, `entitlement_id`, `pool_id`, `scope`) used for canonical
  shared-pool resolution. Harness/host are observer dimensions and never new
  pools by themselves. See [`resource-identity.md`](resource-identity.md).
- `identity.observer.node/harness`: machine/harness topology when applicable,
  explicitly null when unknown or not applicable.
- `provenance.kind/source`: how the fact was obtained and which non-secret
  emitter reported it.
- `observed_at` and `stale_after`: when the fact was true at the source and
  when it stops supporting fresh current-state decisions.
- `signal.type/unit/window/facts`: one normalized signal with structured
  unknowns represented as null. The v1 types are `quota_usage`,
  `failure_observation`, `seat_state`, `collector_health`, `credit_balance`,
  `rate_limit` (RPM/TPM ceilings, gh-153), and `cost_budget` (gh-155), the
  metered-dollar-cap capacity class.

### `cost_budget` — money as capacity

A metered API key with a dollar cap is capacity: the question Metewright
answers is "how much budget is left before the cap", not "what did we spend".
`facts` carries `spent` (spend to date this period), `cap` (ceiling), and
`reset_at` (period end), all nullable for explicit unknowns, plus an optional
ISO-4217 `currency` (default: `signal.unit`, e.g. `usd`). Currency is compared
case-insensitively. Optional `facts.label` distinguishes independent budget
meters on the same seat/key (for example a team cycle cap and an organization
cap); each labeled meter keeps its own newest reading and degraded meters gate
independently. The signal is **not** a billing surface: no invoices, no
per-task cost attribution (allocation consumption reports already cover
task-level usage). Declared static pricing stays in `seats[].plan.billing`.

Collectors: any probe that reads a provider billing/usage API or a fleet
gateway's metering may emit it. The Cursor probe's Team Admin spend path emits
`cost_budget` for the per-user cycle spend limit when an admin key is
configured. The manual fallback is
`metewright attest-budget --provider P --seat S --spent 14.2 --cap 50 --currency usd --reset-at <period end>`
(or `POST /v1/observations` / MCP `report_quota_observation`). Validate with
`python scripts/validate_cost_budget.py`.

The canonical schema is [`../schemas/observation.schema.json`](../schemas/observation.schema.json).

## `credit_balance` signals

`credit_balance` is the factual signal for use-it-or-lose-it subscription or
promotional credits. Its facts are:

- `remaining` (required, number or explicit null): unspent balance.
- `expires_at` (optional timestamp or explicit null): when unspent balance
  evaporates.
- `pool` (optional): provider/operator label distinguishing independent grants
  or wallets. In v1 each emitted pool is treated as an independently required
  credit dimension: if its newest fresh reading expires or drains, that pool
  gates the seat. Producers whose multiple grants are interchangeable should
  aggregate them before emission instead of splitting one fungible balance.

`signal.unit` is constrained to `credits` or `usd`. Emitters use
`window.kind=unknown` (or `billing_period` when the provider frames the grant
that way); the window never supplies recovery semantics. A null window is
still schema-tolerated for providers that do not model credit grants as any
kind of period, but it does not split a credit pool.

Credit expiry is **not** a quota-window reset. `expires_at` is the time
capacity disappears; `reset_at` on `quota_usage` is the time window capacity
returns. They are surfaced in separate fields because treating evaporation as
recovery would invert operator intent. A past `expires_at` derives `expired`;
a non-positive `remaining` derives `exhausted`; missing or unknown expiry
derives `unknown` rather than assumed rollover. Independent pools retain
independent latest readings.

The forecast surface treats credit burn as advisory inference: it reports
time-to-expiry, the observed burn rate within the current grant, projected
spend before expiry, and projected unspent-credit evaporation. It never
invents a burn rate from one reading and never assumes renewal or rollover.

Validator: [`../scripts/validate_credit_expiry.py`](../scripts/validate_credit_expiry.py).

## Failure taxonomy

`failure_observation` uses this closed v1 taxonomy:

| Class | Meaning | Derived state |
|---|---|---|
| `quota_exhausted` | Subscription/window quota is consumed | `exhausted` |
| `rate_limited` | Short-term rate ceiling rejects or constrains use | `constrained` |
| `billing_or_credits` | Billing, credit, or payment capacity is unavailable | `expired` |
| `auth_expired` | Credential or authorization is expired/invalid | `expired` |
| `misconfigured` | Local setup prevents measurement or use | `unknown` |
| `provider_error` | Provider-side failure with no quota meaning | `unknown` |
| `aborted_or_timeout` | Run/probe aborted or timed out | `unknown` |
| `unknown` | Failure cannot be classified confidently | `unknown` |

The taxonomy distinguishes quota exhaustion from rate limiting because their
recovery semantics differ. Billing/credit and authentication failures are
explicitly separate from provider errors so operators can act on them.

## Rate-limit capacity class (`rate_limit`)

RPM/TPM ceilings are a capacity class distinct from subscription quota
windows: a seat can hold quota and still be unusable *right now* because it
sits at its rate ceiling. Before `rate_limit`, this was only visible after a
call failed (`failure_observation.facts.class = "rate_limited"`).

A `rate_limit` signal carries `unit` `requests` or `tokens`, a `window`
(normally `{"kind": "rolling", "duration": "PT1M"}` or null duration when the
provider does not say), and `facts`:

| Fact | Meaning |
| --- | --- |
| `limit` | Ceiling for the window (null when not exposed) |
| `remaining` / `used` | At least one is required; `remaining` wins, else `limit - used` |
| `reset_at` | When the rolling window replenishes (null when unknown) |
| `retry_after_seconds` | Optional; set when derived from a 429 `retry-after` |
| `model` | Optional per-model scope; part of the window key |

Derivation rules:

- `rate_limit` does **not** compete with quota evidence in steps 3–7 below.
  After the quota-derived state is selected, a fresh `rate_limit` reading
  with `remaining <= 0` whose `reset_at` is still ahead **floors** the seat at
  `constrained` (only `available`/`unknown` are lowered; `exhausted`,
  `expired`, and `disabled` stand). The seat `reset_at` becomes the latest
  at-ceiling window reset.
- A rate ceiling never derives `exhausted`, and quota windows keep their own
  state — a rate-limited seat still reports its quota window as `available`.
- Each window (keyed by unit, window kind/duration, and model) is labeled
  `at_ceiling`, `headroom`, `reset_passed`, `stale`, or `unknown`. Only
  fresh `headroom`/`at_ceiling` windows carry a `remaining_ratio`; stale,
  reset-passed, and unmeasurable windows report `remaining_ratio: null`.
  Absent or stale rate evidence is never converted into headroom.

Snapshots expose these as the `rate_limits` array (see
[`../schemas/snapshot.schema.json`](../schemas/snapshot.schema.json)).

## Deterministic state derivation

The v1 derivation rules are intentionally simple and auditable:

1. Validate every observation against the schema and semantic time ordering.
2. Apply clock-skew tolerance: ignore observations more than five minutes in
   the future. Treat observations within five minutes in the future as usable,
   but clamp their effective ordering time to `now`; distributed collectors are
   not expected to have perfectly synchronized clocks. Then ignore observations
   where `now` is after `stale_after`.
3. Derive a candidate state from each remaining observation:
   - `quota_usage`: `exhausted` when `used >= limit`; `constrained` when at
     most 20% remains; otherwise `available`; `unknown` when values are null
     or the limit is non-positive.
   - `cost_budget`: same rule with `used = spent`, `limit = cap` — `spent >= cap`
     is `exhausted`, at most 20% of the cap left is `constrained`, unknown
     spend or cap stays `unknown`. A budget meter bounds every use of its
     seat/key: the newest fresh degraded reading constrains the seat even when
     a newer percent-quota reading has headroom, while a newer reading for the
     same meter supersedes an older at-cap reading.
   - `failure_observation`: use the taxonomy table above.
   - `credit_balance`: `expired` when `expires_at` has passed, `exhausted`
     when `remaining` is non-positive, `available` when positive balance has
     future expiry, and `unknown` when expiry/balance evidence is missing.
   - `seat_state`: use the attested state directly; `disabled` is an operator-supplied operational removal state.
   - `rate_limit`: excluded here and applied afterwards as a `constrained`
     floor (see the rate-limit capacity class section above).
   - Unknown future signal types derive `unknown` rather than failing closed.
4. A `constrained` or `exhausted` quota candidate stops constraining current
   state after its `facts.reset_at` has passed. Passing reset does **not**
   prove the seat is available; with no fresher positive evidence the result
   is `unknown`. Credit expiry is exempt from this reset recovery: evaporation
   is terminal unless newer credit evidence appears.
5. Among remaining candidates, the newest `observed_at` wins.
6. If multiple observations share that newest timestamp, provenance precedence
   is: `official-api` > `probe`/`functional` > `manual` > `observed-failure` >
   `inferred`. Functional canaries share the probe tier so a direct canary does
   not silently outrank same-time quota evidence; disagreement is conflict.
7. If the strongest observations at that timestamp disagree about state, the
   result is `unknown` with no reset or basis. Conflicting evidence is never
   averaged or hidden.
8. Manual attestation is evidence valid only until its own `stale_after`; it
   is not a permanent override. A manual `disabled` attestation excludes the
   seat from allocation while fresh, and a fresher `available` attestation is
   the re-enable path. A newer or stronger observation can supersede
   it under the same deterministic rules.

Canonical resource identity is resolved before strict pool interpretation:
observations that resolve to one portfolio pool are derived together once,
while unresolved, ambiguous, or conflicting mappings are unknown-scope rather
than merged. The legacy per-seat derivation above remains for compatibility;
`resource_pools` in fleet status is the canonical consumer surface. See
[`resource-identity.md`](resource-identity.md).

## Concurrency capacity class (parallel-session ceilings)

Seats can cap concurrent agent sessions independently of quota. A
`concurrency` signal reports that ceiling:

```json
{"type": "concurrency", "unit": "concurrency", "window": null,
 "facts": {"active": 3, "limit": 3}}
```

`window` is `null` or `{"kind": "per_request", "duration": null}`. Sources,
in any combination:

- provider-reported session caps, where a probe can see them;
- observed contention failures — attest them as a `concurrency` signal with
  `observed-failure` provenance and `active == limit`;
- the lease-derived fallback — a seat declaring
  `seats[].capabilities.max_concurrency` gets a synthetic signal
  (`inferred`, source `metewright-allocations`) from its live allocation
  lease count, with no provider support needed.

Derivation keeps the classes distinct. `concurrency` never takes part in
quota derivation, so free session slots cannot fabricate quota availability.
When the tightest fresh source has `active >= limit`, a seat whose quota
derives `available` is floored to `constrained`. The snapshot then reports
`constraint: "concurrency"`, `quota_state: "available"` and
`availability.basis: "session_ceiling"`. A quota-exhausted seat stays
`exhausted` with `constraint: null`. Stale or absent concurrency evidence
gives `concurrency.known: false` and a null `session_headroom`, never
invented headroom. Validate with `python scripts/validate_concurrency_class.py`.

The executable contract is [`../scripts/validate_observation.py`](../scripts/validate_observation.py).
It validates positive and negative schema fixtures, then checks derivation
fixtures covering conflict resolution, stale data, reset recovery, and manual
attestation. Run:

```bash
python scripts/validate_observation.py
```
