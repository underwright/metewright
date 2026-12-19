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
  unknowns represented as null. The initial types are `quota_usage`,
  `failure_observation`, `seat_state`, `collector_health`, and `rate_limit`.

The canonical schema is [`../schemas/observation.schema.json`](../schemas/observation.schema.json).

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
   - `failure_observation`: use the taxonomy table above.
   - `seat_state`: use the attested state directly; `disabled` is an operator-supplied operational removal state.
   - `rate_limit`: excluded here and applied afterwards as a `constrained`
     floor (see the rate-limit capacity class section above).
   - Unknown future signal types derive `unknown` rather than failing closed.
4. A `constrained` or `exhausted` candidate stops constraining current state
   after its `facts.reset_at` has passed. Passing reset does **not** prove the
   seat is available; with no fresher positive evidence the result is
   `unknown`.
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
