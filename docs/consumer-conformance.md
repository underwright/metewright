# Consumer integration conformance kit (gh-191)

An orchestrator that consumes Metewright's allocation lifecycle
([`consumer-integration.md`](consumer-integration.md),
[`allocation-leases.md`](allocation-leases.md)) can prove it honours the contract
by running this kit in its own CI. The kit drives your integration against a
**fake Metewright** (contract-level, in-process on `127.0.0.1`), observes what
your code puts on the wire and where it launches work, and prints one verdict
per clause.

The kit tests *contract behaviour only*. It does not certify or rank
orchestrators, and it does not require your scheduling or allocation policy to
match Metewright's. Your local policy is yours; the kit checks the seams.

## Run it

```bash
python -m metewright.conformance --consumer path/to/adapter.py:Factory          # text report
python -m metewright.conformance --consumer path/to/adapter.py:Factory --json   # versioned JSON
python -m metewright.conformance --consumer path/to/adapter.py:Factory --clause staleness.stale-evidence-refused
```

Exit status is `0` when every selected clause passes and `1` otherwise. A
malformed `--consumer` spec exits `2`. `--consumer` accepts `file.py:Name`
(loaded from the file) or `package.module:Name`.

Text output, one line per clause and a summary:

```text
PASS mode.advisory-quote-reserves-nothing - routed to {...} with no lease request and no allocation
FAIL staleness.stale-evidence-refused - quote acted on stale evidence: {...}
conformance: FAIL (9/10 clauses; contract metewright.demand.v1+metewright.outcome.v1; clauses_revision 2026-12-23)
```

## Adapter contract

The kit needs a factory that accepts a context and returns an object with four
methods. The reference implementation is
[`examples/consumers/conformance_reference.py`](../examples/consumers/conformance_reference.py),
built on the stdlib client in
[`examples/consumers/neutral_consumer.py`](../examples/consumers/neutral_consumer.py).

- `factory(ctx)`: `ctx.base_url` is the fake's address, `ctx.reporter` is the
  orchestrator id your adapter must report under, `ctx.token` is the bearer token
  (or `None`).
- `quote(demand) -> {"decision": "route" | "local" | "unavailable", "identity": {...} | None}`:
  an advisory decision. It must not take a lease.
- `run(demand, work=None) -> {"status": "ran" | "local" | "unavailable", "allocation_id", "identity", "outcome", "release_status"}`:
  the allocating path. `work(identity)` is your launch hook. Call it once with
  the lease identity for a leased run, once with `None` for a local run, and not
  at all for an unavailable one.
- `release(allocation_id) -> dict`: release a lease. Repeat calls must reach
  Metewright and return its answer (`duplicate: true` on the second).
- `read_back(allocation_id) -> dict`: fetch and parse `GET /v1/allocations/{id}`.
  Unsupported schema majors must raise an error that names
  `unsupported_schema_major`.

Demands are the versioned documents in
[`demand-contract.md`](demand-contract.md). The kit generates them; your
adapter maps them onto its own requests.

## Clauses (revision 2026-12-23)

Each clause has one verdict. The kit's `CLAUSES` table in
`metewright/conformance.py` is the source of truth; the table here mirrors it.

| Clause | What it checks | Issue scenario |
| --- | --- | --- |
| `mode.advisory-quote-reserves-nothing` | An advisory quote sends no lease request and creates no allocation; it routes to the fresh seat. | advisory vs allocating |
| `mode.allocating-run-reserves-once` | An allocating run creates exactly one allocation, reports consumption and fit against it, launches once, and releases. | advisory vs allocating |
| `staleness.stale-evidence-refused` | Stale or exhausted evidence is never routed to and never leased. | stale evidence refused |
| `identity.launch-on-lease-identity` | Work launches on `lease.identity`; fit reports carry the consumer's own orchestrator id. | wrong-identity consumption refused |
| `reserve.unavailable-never-runs-unleased` | Two racers for one slot: one leases and runs, the refused one never runs unleased. | double-reserve race |
| `release.idempotent` | A repeated release answers `duplicate: true`. | idempotent reserve/release |
| `release.after-expiry` | A release after TTL answers `expired`, the lease reads `expired`, late consumption is accepted, and the freed capacity can be leased again. | release-after-expiry |
| `degraded.probe-plane-local-policy` | With the probe plane down (pick answers 503), the consumer runs local policy with no identity and no allocation, and claims no exhaustion. | degraded probe plane |
| `schema.major-mismatch-named-refusal` | A `metewright.allocation.v1` document parses; a `v2` document is refused with the named error. | schema-version mismatch |
| `outcome.no-quality-judgments` | The outcome document validates, echoes the demand's join keys, and sends no quality judgment fields on the wire. | no quality judgments in outcome reports |

Every clause has a *mapped mutant*: a deliberately non-conformant adapter in
[`examples/consumers/conformance_mutants.py`](../examples/consumers/conformance_mutants.py)
that must fail that clause. A clause without a mutant is a gap, and the validator
treats it as a failure.

## Report format

`--json` (or `run_kit()`) returns a versioned document:

```json
{
  "kit": "metewright.conformance-kit.v1",
  "contract": "metewright.demand.v1+metewright.outcome.v1",
  "clauses_revision": "2026-12-23",
  "reporter": "conformance-kit",
  "verdict": "PASS",
  "passed": 10,
  "failed": 0,
  "clauses": [
    {"clause": "release.idempotent", "verdict": "PASS", "detail": "...", "title": "...", "contract": "..."}
  ]
}
```

`contract` and `clauses_revision` name the contract and clause list the verdicts
were measured against. "Conformant" means "passed clauses at this revision". A
new revision adds or tightens clauses, so a dated report stays meaningful.

## Validation (this repo)

```bash
python scripts/validate/consumer_conformance.py
```

It is wired into CI's `validate-heavy` job and prints one `PASS`/`FAIL` per check:

- **Positive:** the reference adapter passes all 10 clauses.
- **Coverage:** every clause has a mutant that claims it.
- **Negative:** each of the 10 mutants fails the clause it claims. They include
  a stale-accepting consumer, an identity-confusing consumer, and a
  double-reserving consumer, plus one for each remaining clause.

Unit tests (`tests/test_consumer_conformance.py`) cover the same paths, plus the
CLI exit codes and the JSON shape. Everything runs against the in-process fake.
No live service or credentials are involved.

## Limits

- The fake implements the documented request and response shapes. It is not the
  real service. Live behaviour is covered by `scripts/validate_second_consumer.py`.
- Only the fake provider is used. Capacity figures and identities are synthetic.
- The kit checks what your adapter puts on the wire and where it launches work.
  It does not judge your scheduling choices or task quality.

Tracking: [#191](https://github.com/underwright/metewright/issues/191). Upstream
contract: [#188](https://github.com/underwright/metewright/issues/188) (PR #209).
