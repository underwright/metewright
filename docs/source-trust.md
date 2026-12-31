# Source trust, freshness, and reconciliation

Issue: #206  
Status: initial implementation  
Validator: `python scripts/validate_source_trust.py`

Metewright evidence is useful only when a caller can tell *which source produced
it*, whether that source is currently healthy, and whether the evidence is
strong enough for a strict admission decision. The source-trust matrix makes
that support contract data instead of tribal knowledge.

## Matrix as data

Every entry in `metewright/agents.json` must carry a `source_trust` object. A
probe without one fails manifest validation, so a new probe cannot ship silently
without a support classification. The matrix records:

- `decision_class`: `strict-capable`, `advisory-only`, or `display-only`;
- `scopes`: the resource scopes the probe can observe;
- `method`: the collection surface and mechanism;
- `unit_reset_semantics`: units, windows, and reset meaning;
- `authorized_configurations`: operator-authorized configurations under which
  collection is expected to run;
- `known_limitations`: semantic and coverage limits;
- `fixture_refs`: synthetic fixture files and/or fixture-bearing validators for the mapping;
- `verified_at`: the ISO date the entry was last reviewed;
- `freshness`: evidence lifetime and failed-collection behavior;
- `reconciliation`: the same-scope conflict rule;
- `authorization`: the operator-declared authorization basis and review note;
- `stability`: upstream stability risk and fallback behavior.

Decision classes mean:

- **strict-capable** — fresh evidence may be considered for strict admission
  when the operator has authorized the configuration and the evidence otherwise
  satisfies the demand contract. This is not a legal determination; it is a
  machine-readable support classification.
- **advisory-only** — evidence may inform advisory status, picks, and human
  review, but strict preflight must refuse it for a required constraint.
- **display-only** — the source exposes authentication/status display only. It
  must not be treated as capacity evidence.

`metewright probes` and `GET /v1/probes` expose `support_class`, `verified_at`,
and a compact `support` object for each registered probe. Snapshot signals also
carry a compact `source_trust` label, and `snapshot.strict_evidence` reports
whether the evidence selected for the advisory state could be used by strict
admission. Probe and functional-canary provenance can carry strict authority;
manual, inferred, foreign, unregistered, stale, or conflicting sources are
never upgraded to strict authority. Strict preflight additionally requires the
matrix `scopes` list to cover the capacity class of the signal being used:
`subscription-quota`, `rate-limit`, budget, concurrency, and local-compute
evidence are distinct support scopes.

## Freshness and reconciliation policy

Evidence freshness is per observation: `observed_at` must not be in the future
beyond clock-skew tolerance, and current time must be no later than
`stale_after`. Probe matrices declare the normal evidence lifetime
(`freshness.evidence_stale_seconds`, currently matching the collector default
of 900 seconds unless configured otherwise; `scope_stale_seconds` records that
policy per declared resource scope). Stale rows remain visible as
evidence but cannot produce a fresh strict AVAILABLE answer.

Within one capacity scope, reconciliation is:

1. fresher evidence wins;
2. at equal freshness, higher-provenance evidence wins;
3. if strongest same-scope evidence still disagrees, the derived state is
   `unknown` with `conflict=true`; strict admission must refuse rather than
   picking a convenient green reading;
4. distinct resource scopes or independent quota pools are not collapsed into
   one false conflict.

## Adapter failure/degraded behavior

Every collection emits a `collector_health` operational event. It records probe
identity, status, error class, cost class, duration, support class, and support
verification date. An adapter-failure health row (`misconfigured`,
`provider_error`, `aborted_or_timeout`, or `unknown`) is an invalidation
watermark: older affirmative capacity evidence from that same source is permanently
excluded from current-state derivation, even if a later collection health row
succeeds without carrying fresh capacity evidence. When no fresh post-failure
same-source capacity evidence exists, the source is surfaced in
`snapshot.degraded_sources`.

This is deliberately stricter than normal staleness: a broken adapter cannot
confirm that a prior green reading is still meaningful. Evidence-bearing
provider states such as `auth_expired`, quota exhaustion, credit exhaustion,
and rate limiting remain ordinary evidence rather than being erased. A later
successful collection can re-establish authority only by carrying fresh
capacity evidence; health success by itself never resurrects pre-failure green
evidence. No failure is converted into indefinite green, and no
successful-but-empty measurement is interpreted as availability.

## Copilot endpoint review note

`copilot-internal-user-probe` calls the non-public
`GET https://api.github.com/copilot_internal/user` endpoint. Its matrix entry
is **advisory-only** because no documented public authorization basis exists
for third-party strict reliance. The declared basis is narrow: an operator-owned
GitHub/Copilot user token, already visible to the harness environment, used
read-only against the same endpoint the Copilot client uses.

Stability risk is high: GitHub may rate-limit, change, or withdraw the endpoint
without notice. If the response shape or authorization behavior changes, the
probe must fail closed (`auth_expired` or `provider_error`), emit collector
health, invalidate older same-source evidence, degrade the seat to `unknown`,
and require manual/official evidence or a separately authorized adapter. It
must not infer availability from an error, scrape another private surface, or
present the internal endpoint as an official signal.

Validate the executable matrix, reconciliation, and degradation contract with:

```bash
python scripts/validate_source_trust.py
```
