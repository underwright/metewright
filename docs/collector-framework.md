# Collector framework

Issue: #16  
Status: initial implementation

Metewright collectors run beside the harness that owns the credential. They
emit sanitized `metewright.observation.v1` documents; credentials, raw provider
responses, shell environment, cookies, and secret-bearing CLI output are never
sent to the service.

## Probe lifecycle

The probe interface in `metewright/probes.py` has four lifecycle pieces:

1. **Registry** — `PROBES` maps stable probe names to implementation classes.
2. **Discovery** — `probe.discover(options)` reports whether required local
   inputs are present without reading or emitting credential values.
3. **Collection** — `probe.collect(options)` returns quota/failure observations
   plus structured status, error class, detail, cost class, and duration.
4. **Ingestion** — the collector validates every emitted observation against
   the observation schema before writing it to the append-only journal.

Every collection also emits a `collector_health` observation containing probe
name, probe version, status, error class, cost class, duration, and source-trust
support labels. A dead or misconfigured probe therefore produces explicit
failure/unknown evidence and freshness metadata rather than silently implying
availability. An adapter-failure health row (`misconfigured`,
`provider_error`, `aborted_or_timeout`, or `unknown`) is an invalidation
watermark: older same-source affirmative capacity evidence is excluded immediately instead
of coasting green until `stale_after`, and a later health success alone does
not resurrect it. Fresh post-failure capacity evidence is required; while no
such evidence exists, the degraded source is visible in snapshots. The full
support matrix, decision classes, reconciliation rule, and Copilot authorization
note are in [`docs/source-trust.md`](source-trust.md).

Every shipped probe's `metewright/agents.json` manifest entry must carry a
complete `source_trust` object. Manifest validation fails when it is absent or
incomplete, so a new probe cannot silently enter the fleet as unclassified
evidence.

`metewright collect` runs one iteration by default. `--iterations` and
`--interval-seconds` provide simple polling. Probe implementations receive a
timeout option; network probes must enforce it in their I/O calls. The initial
framework does not claim to hard-kill arbitrary plugin code.

## Initial probes

### `fixture`

Replays one observation or a list of observations from a JSON file. This is the
contract-test probe: valid fixture observations are ingested, malformed fixture
observations are rejected before persistence.

### `claude-code-usage-probe`

First real harness probe. It supports two paths:

- live-shaped collection: read an unexpired Claude Code OAuth access token from
  the harness-local config directory and call the non-generative Claude OAuth
  usage endpoint;
- recorded collection: parse a faithfully recorded usage response fixture for
  deterministic validation. The checked-in fixture is derived from the sanitized `unitcraft/claude-limits` usage fixture and includes both legacy and `limits[]` shapes so deduplication is exercised.

The probe maps session, weekly, and model-scoped windows to `quota_usage`
observations using percent units, `PT5H` or `P7D` rolling windows, structured
reset timestamps, and no raw response payload. It does not refresh tokens or
write credential files. Expired/absent auth produces `auth_expired` failure
evidence; timeouts produce `aborted_or_timeout`; other collection failures
produce `provider_error` or `unknown`.

### `codex-appserver-probe`

Codex CLI / ChatGPT subscription probe. It spawns the harness-local
`codex app-server` over stdio, performs the JSON-RPC `initialize` handshake,
and calls the non-generative `account/rateLimits/read` method. Primary and
secondary windows are classified by `windowDurationMins` (not slot names) into
percent-unit `quota_usage` observations with ISO-8601 durations and reset
timestamps. Multi-bucket `rateLimitsByLimitId` responses retain each bucket
separately. `ordinaryUsageAllowed: false`, `rateLimitReachedType`, and
`spendControlReached` become explicit failure evidence instead of inferred
availability. Login/auth errors, unsupported methods, missing windows,
malformed responses, and timeouts are mapped to the shared taxonomy. The probe
never reads, copies, or persists the Codex credential; stderr is discarded and
reset-credit details are excluded from the request. See
[`docs/codex-provider.md`](codex-provider.md) and validate with
`python scripts/validate_codex.py`.

### `antigravity-usage-probe`

Antigravity (`agy`) subscription probe. It runs the local non-generative
`agy usage --json` command and maps quota buckets (weekly / 5-hour) to
percent-unit `quota_usage` observations. Disabled buckets are skipped. Missing
CLI or malformed responses map to the shared taxonomy. Validate with
`python scripts/validate_antigravity.py`.

### `copilot-internal-user-probe`

GitHub Copilot subscription probe. It reads an existing harness-local GitHub
token from `COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token`
and calls the non-generative `copilot_internal/user` endpoint. Finite `chat`,
`completions`, and `premium_interactions` snapshots become percent-unit
`quota_usage` observations with a monthly `P1M` window and the endpoint's reset
timestamp. Unlimited snapshots become one explicit `seat_state: available`
observation instead of a fabricated 100% finite window; snapshots without a
quota are skipped, and a response with no usable snapshots yields explicit
`unknown`. Missing tokens, rejected tokens, HTTP 429, timeouts, malformed
responses, and non-loopback URL overrides map to the shared taxonomy. The token
is used only in the request authorization header and is never logged or
persisted. See [`docs/copilot-provider.md`](copilot-provider.md) and validate
with `python scripts/validate_copilot.py`.

### `muse-usage-probe`

Muse Code provider probe. It runs Muse CLI 1.4.13+ `muse usage --json`, a
non-generative local allowance query, and maps five-hour plus weekly subscription
windows to percent-unit `quota_usage` observations. The probe version/help-gates
the CLI before invoking `usage` because older Muse builds may treat an unknown
subcommand as a prompt. Live polls disable launcher update/login/install side
effects through Muse environment variables and never read or persist credentials.
`allowance: null` pay-as-you-go/no-subscription accounts become explicit
`unknown` seat state rather than fake exhaustion. See
[`docs/muse-code-provider.md`](muse-code-provider.md) and validate with
`python scripts/validate_muse.py`.

## Rate-limit signals

Probes that see provider rate metadata emit `rate_limit` observations (see
[observation contract](observation-contract.md#rate-limit-capacity-class-rate_limit))
via `metewright.probes.rate_limit_observations(options, source, headers, rate_limited=...)`.
`parse_rate_limit_headers` recognises three header families and keeps only
numeric/time values:

- GitHub-style `x-ratelimit-{limit,remaining,used,reset}` (requests);
- OpenAI-style `x-ratelimit-{limit,remaining,reset}-{requests,tokens}`
  (reset durations such as `6m0s`);
- Anthropic-style `anthropic-ratelimit-{requests,tokens}-{limit,remaining,reset}`.

On a 429 with only `retry-after`, an at-ceiling `requests` reading
(`remaining: 0`) resetting after the delay is recorded alongside the
`failure_observation`. Headers with no remaining/used count emit nothing —
values are never guessed. The Copilot and Devin probes attach rate readings
on 429 today; other probes adopt the helper as their transports expose
headers. Readings are advisory only: Metewright never throttles traffic.
### `local-compute-probe`

Node-local GPU/CPU headroom probe (gh-157). It reads `nvidia-smi`, `/proc/meminfo`,
and the load average, then emits one node-bound `local_compute` observation per
cycle. Unmeasured resources stay `null`. See [`docs/local-compute.md`](local-compute.md)
and validate with `python scripts/validate_local_compute.py`.

## Manual attestation

`metewright attest` is the lowest-tier collector fallback. It creates a
schema-valid `seat_state` observation with `manual` provenance and an operator
selected expiry (`--stale-seconds`). Manual attestations are evidence with
finite freshness, not permanent overrides.

## Security discipline

Collector validation uses a canary credential through a local recorded HTTP
path and verifies that the credential is used only in the authorization header
and never appears in the persisted journal. Test-only endpoint overrides are restricted to loopback servers so credentials cannot be redirected to a remote host. Probe authors must keep the same
rule: parse only required numeric/time fields and never persist raw response
bodies, headers, environment variables, cookies, or credential blobs.

Run the executable contract:

```bash
python scripts/validate_collector.py
```
