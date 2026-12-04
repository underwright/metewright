# Codex provider research and probe

Issue: #42. This note records which Codex CLI / ChatGPT subscription capacity
facts are machine-readable, how the probe maps them, and what remains unknown.

## Sources checked

- Codex CLI `0.174.0` `app-server` protocol schema, generated locally with
  `codex app-server generate-json-schema --out <dir> --experimental`.
- A live, non-generative `account/rateLimits/read` response from a signed-in
  Codex CLI, inspected only for field shape. Account identifiers, balances,
  reset-credit details, and raw response bodies were not retained.
- Prior-art notes from the quota-collection research (`agent-usage`,
  `cclimits`).

## Protocol

The probe spawns the harness-local CLI as:

```bash
codex app-server --listen stdio://
```

then performs the minimum JSON-RPC exchange:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"metewright","version":"0.1.0"},"capabilities":{"experimentalApi":false}}}
{"jsonrpc":"2.0","method":"initialized","params":{}}
{"jsonrpc":"2.0","id":2,"method":"account/rateLimits/read","params":{"excludeResetCreditDetails":true}}
```

`excludeResetCreditDetails` keeps the optional reset-credit detail rows out of
the response. The probe never asks for or persists account identity, email,
organization metadata, credits balance, or credential material. The child's
stderr is discarded so CLI diagnostics cannot reach the journal.

## Machine-readable versus manual-only fields

| Field | v1 source | Disposition |
|---|---|---|
| Five-hour used percent | `rateLimits.*.primary.usedPercent` | Machine-readable |
| Five-hour reset time | `rateLimits.*.primary.resetsAt` | Machine-readable when present; explicit null otherwise |
| Weekly used percent | `rateLimits.*.secondary.usedPercent` | Machine-readable |
| Weekly reset time | `rateLimits.*.secondary.resetsAt` | Machine-readable when present; explicit null otherwise |
| Window length | `windowDurationMins` | Machine-readable; windows are classified by minutes, not slot names |
| Plan type | `planType` | Sanitized metadata retained as a fact |
| Multi-bucket limits | `rateLimitsByLimitId` | Machine-readable; each bucket is retained separately |
| Ordinary usage blocked | `ordinaryUsageAllowed` | Machine-readable; false becomes explicit failure evidence |
| Reached reason | `rateLimitReachedType` | Machine-readable; maps to quota or billing failure classes |
| Spend control reached | `spendControlReached` | Machine-readable; maps to billing/credits evidence |
| Credits balance / reset-credit details | Not requested | Unknown; never converted into subscription windows |
| Exact prompt/token denominator | Not exposed; output is percent-only | Unknown; do not invent `limit` except the normalized percent scale |
| API-key-only auth | App-server may answer but cannot expose subscription windows | Explicit unknown, never fake availability |

## Window mapping

The probe classifies windows by `windowDurationMins`:

| Duration | Observation window | `limit_kind` |
|---|---|---|
| 300 minutes | rolling `PT5H` | `five_hour` |
| 10080 minutes | weekly `P7D` | `weekly` |
| other whole hours | rolling `PT<n>H` | `window_<minutes>m` |
| other whole days | rolling `P<n>D` | `window_<minutes>m` |
| other minutes | rolling `PT<n>M` | `window_<minutes>m` |
| missing | unknown, duration null | `unknown` |

Percent values use the normalized 0–100 scale with `limit=100`. `resetsAt` is
an epoch-seconds value converted to ISO-8601 UTC. When the response contains
multiple `rateLimitsByLimitId` buckets, `limit_kind` is prefixed with the
bucket's `limitId` so derivation and prediction do not collapse distinct
buckets.

## Blocked capacity

Codex can expose quota windows that still have capacity while the backend
reports ordinary usage as blocked. The probe does not emit those windows as
fresh availability in that case. Instead it emits one `failure_observation`:

- `rateLimitReachedType` containing `credits_depleted`, or
  `spendControlReached: true` → `billing_or_credits`;
- `rateLimitReachedType` containing `usage_limit_reached` or
  `rate_limit_reached`, or `ordinaryUsageAllowed: false` without a more
  specific reason → `quota_exhausted`.

The failure carries the first available window reset time as a recovery hint.
Recovery still requires a fresh positive observation; a passed reset time does
not prove availability.

## Failure handling

| Condition | Failure class |
|---|---|
| JSON-RPC login/auth/unauthorized error | `auth_expired` |
| `account/rateLimits/read` method not found | `misconfigured` (upgrade Codex CLI) |
| Codex binary missing or app-server unavailable | `misconfigured` |
| Timeout or app-server exited before answering | `aborted_or_timeout` / `provider_error` |
| Malformed response or missing `rateLimits` | `provider_error` |
| Response contains no usable windows | `seat_state: unknown` |

## Security discipline

- The CLI owns its local ChatGPT/Codex credential. Metewright does not read,
  copy, refresh, or persist it.
- Only numeric percentages, durations, reset timestamps, and non-secret plan /
  limit metadata are emitted.
- JSON-RPC error text is redacted before it becomes an excerpt.
- The app-server child runs with remote-control registration disabled and
  discards stderr.
- `--codex-home` may point at an alternate harness-local Codex home, but the
  probe never reads credential files itself.

## Validation

The fixture-backed positive and negative executable contract is:

```bash
python scripts/validate_codex.py
```

It validates recorded-response mapping, single-bucket fallback, the real stdio
JSON-RPC handshake through a fake app-server, blocked quota and depleted-credit
classification, explicit unknown for missing windows, auth expiration, method
not found, malformed responses, timeouts, missing binaries, and secret canary
redaction.

## References

Checked 2026-12-04:

- [Codex CLI](https://github.com/openai/codex)
- Local `codex app-server generate-json-schema` output for `codex-cli 0.174.0`
- [agent-usage](https://github.com/kitsuyui/agent-usage)
- [cclimits](https://github.com/cruzanstx/cclimits)
