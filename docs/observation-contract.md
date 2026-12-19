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
- `identity.provider/account/seat`: capacity identity; account may be null,
  never a credential identifier.
- `identity.observer.node/harness`: machine/harness topology when applicable,
  explicitly null when unknown or not applicable.
- `provenance.kind/source`: how the fact was obtained and which non-secret
  emitter reported it.
- `observed_at` and `stale_after`: when the fact was true at the source and
  when it stops supporting fresh current-state decisions.
- `signal.type/unit/window/facts`: one normalized signal with structured
  unknowns represented as null. The v1 types are `quota_usage`,
  `failure_observation`, `seat_state`, `collector_health`, and
  `credit_balance`.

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
   - `failure_observation`: use the taxonomy table above.
   - `credit_balance`: `expired` when `expires_at` has passed, `exhausted`
     when `remaining` is non-positive, `available` when positive balance has
     future expiry, and `unknown` when expiry/balance evidence is missing.
   - `seat_state`: use the attested state directly; `disabled` is an operator-supplied operational removal state.
   - Unknown future signal types derive `unknown` rather than failing closed.
4. A `constrained` or `exhausted` quota candidate stops constraining current
   state after its `facts.reset_at` has passed. Passing reset does **not**
   prove the seat is available; with no fresher positive evidence the result
   is `unknown`. Credit expiry is exempt from this reset recovery: evaporation
   is terminal unless newer credit evidence appears.
5. Among remaining candidates, the newest `observed_at` wins.
6. If multiple observations share that newest timestamp, provenance precedence
   is: `official-api` > `probe` > `manual` > `observed-failure` > `inferred`.
7. If the strongest observations at that timestamp disagree about state, the
   result is `unknown` with no reset or basis. Conflicting evidence is never
   averaged or hidden.
8. Manual attestation is evidence valid only until its own `stale_after`; it
   is not a permanent override. A manual `disabled` attestation excludes the
   seat from allocation while fresh, and a fresher `available` attestation is
   the re-enable path. A newer or stronger observation can supersede
   it under the same deterministic rules.

The executable contract is [`../scripts/validate_observation.py`](../scripts/validate_observation.py).
It validates positive and negative schema fixtures, then checks derivation
fixtures covering conflict resolution, stale data, reset recovery, and manual
attestation. Run:

```bash
python scripts/validate_observation.py
```
