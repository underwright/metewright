# GitHub Copilot provider research and probe

Issue: #41. This note records which GitHub Copilot CLI / Copilot subscription
capacity facts are machine-readable, how the probe maps them, and what remains
unknown.

## Sources checked

- A live, non-generative `GET https://api.github.com/copilot_internal/user`
  response from a signed-in GitHub CLI token, inspected only for field shape.
  Account login, email, organization metadata, endpoint URLs, and the token
  itself were not retained.
- Prior-art notes from the quota-collection research (`agent-usage`,
  `OpenQuota`).

`copilot_internal/user` is a GitHub-internal endpoint, not a documented public
API. It is used because it is the same non-generative source the Copilot CLI
uses to render quota state. The probe feature-detects response fields instead
of assuming a versioned schema, and treats unexpected shapes as
`provider_error` rather than inventing availability.

## Authorization and stability review

The authorization basis currently recorded for the probe is narrow: the
operator already owns the GitHub/Copilot user token in the harness environment,
and the probe uses it read-only against the same endpoint the Copilot client
uses. That is not a documented public third-party API authorization. The
source-trust matrix therefore classifies Copilot evidence as **advisory-only**;
strict admission must not rely on it for a required constraint.

The endpoint's stability risk is high because GitHub may rate-limit, change, or
withdraw it without notice. If that happens the probe must fail closed: emit
`auth_expired` or `provider_error` plus collector health, invalidate older
same-source evidence, degrade the seat to `unknown`, and wait for manual or
official replacement evidence. It must not infer availability from an error,
scrape a different private surface, or present this endpoint as an official
signal. See [`docs/source-trust.md`](source-trust.md).

## Token sources

The probe reads an existing harness-local token, in order:

1. the environment variable named by `--copilot-token-env`, when provided;
2. `COPILOT_GITHUB_TOKEN`;
3. `GH_TOKEN`;
4. `GITHUB_TOKEN`;
5. `gh auth token`, when `gh` is installed and authenticated.

The token is used only in the request `Authorization: token <token>` header. It
is never logged, returned in discovery detail, written to the journal, or
persisted in any other form. The discovery detail records only the source
category (for example `env:GH_TOKEN` or `gh auth token`).

## Machine-readable versus manual-only fields

| Field | v1 source | Disposition |
|---|---|---|
| Plan type | `copilot_plan` | Sanitized metadata retained as a fact |
| Seat SKU | `access_type_sku` | Sanitized metadata retained as a fact |
| Reset timestamp | `quota_reset_date_utc` (fallback `quota_reset_date`) | Machine-readable; ISO-8601 UTC |
| Per-snapshot reset | `quota_snapshots.*.quota_reset_at` | Machine-readable when non-zero; overrides the top-level reset |
| Chat quota | `quota_snapshots.chat` | Machine-readable |
| Completion quota | `quota_snapshots.completions` | Machine-readable |
| Premium-request quota | `quota_snapshots.premium_interactions` | Machine-readable |
| Remaining percent | `quota_snapshots.*.percent_remaining` | Preferred percent source |
| Remaining count | `quota_snapshots.*.quota_remaining` / `remaining` | Fallback numerator when an entitlement is present |
| Entitlement | `quota_snapshots.*.entitlement` | Fallback denominator and retained metadata |
| Overage state | `quota_snapshots.*.overage_count` / `overage_permitted` | Retained metadata |
| Unlimited seat | `quota_snapshots.*.unlimited` | Machine-readable; becomes explicit available state |
| Per-snapshot observation time | `quota_snapshots.*.timestamp_utc` | Not used for `observed_at`; the collector records its own observation time |
| Token identity, login, email, organizations, endpoint URLs | Response body | Never emitted |

## Mapping

Finite snapshots become `quota_usage` observations:

- `unit`: `percent`
- `window`: `{"kind": "monthly", "duration": "P1M"}`
- `facts.used`: `100 - percent_remaining`, clamped to `0..100`
- `facts.limit`: `100`
- `facts.reset_at`: per-snapshot reset when present, otherwise the top-level
  `quota_reset_date_utc`
- `facts.limit_kind`: the snapshot key (`chat`, `completions`,
  `premium_interactions`)
- `facts.plan_type`, `facts.access_type_sku`, `facts.quota_remaining`,
  `facts.entitlement`, `facts.overage_count`, `facts.overage_permitted`:
  sanitized metadata

If `percent_remaining` is absent, the probe falls back to
`(entitlement - remaining) / entitlement` when the entitlement is positive.
Snapshots with `has_quota: false` are skipped: a feature that is not part of the
plan is not the same as a zero-allowance feature, and must not be reported as
exhausted.

If every usable snapshot is `unlimited: true`, the probe emits a single
`seat_state: available` observation with the reset timestamp and the list of
unlimited snapshot kinds. It does not emit fabricated 100% finite windows. When
finite snapshots and unlimited snapshots coexist, only the finite quotas are
emitted, because the unlimited ones cannot constrain the seat.

A response with no usable finite snapshots and no unlimited snapshots yields
`seat_state: unknown`.

## Failure handling

| Condition | Failure class |
|---|---|
| No token from any source, or discovery finds none | `misconfigured` |
| HTTP 401/403 (rejected or expired token) | `auth_expired` |
| HTTP 429 | `rate_limited` |
| HTTP 5xx or other unexpected status | `provider_error` |
| Invalid JSON or missing `quota_snapshots` | `provider_error` |
| Network timeout | `aborted_or_timeout` |
| Non-loopback `--copilot-user-url` override | `misconfigured` |
| Response with no usable snapshots | `seat_state: unknown` |

`--copilot-user-url` exists for deterministic loopback tests. Any override whose
host is not `127.0.0.1`, `localhost`, or `::1` is refused before a token-bearing
request is sent, so the live credential cannot be redirected.

## Security discipline

- The probe never copies, refreshes, or persists the GitHub token.
- Only percentages, counts, reset timestamps, plan/SKU labels, and overage
  metadata are emitted.
- Error text is redacted before it becomes an excerpt.
- Recorded fixtures are sanitized by hand; live response bodies are never
  committed.

## Validation

The fixture-backed positive and negative executable contract is:

```bash
python scripts/validate_copilot.py
```

It validates recorded finite and unlimited mapping, skipped no-quota snapshots,
per-snapshot reset precedence, loopback live-path token handling, header-only
token use with no journal leakage, missing tokens, rejected tokens, HTTP 429,
HTTP 500, malformed JSON, timeouts, non-loopback overrides, and missing
`quota_snapshots`.

## References

Checked 2026-12-04:

- GitHub Copilot CLI
- `GET https://api.github.com/copilot_internal/user` (internal, undocumented)
- [agent-usage](https://github.com/kitsuyui/agent-usage)
- [OpenQuota](https://github.com/OpenQuota/OpenQuota)
