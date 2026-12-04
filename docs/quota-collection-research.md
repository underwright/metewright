# Quota collection research

Date: 2026-12-03  
Issue: #3  
Feeds: #16 collector framework and probes, #10 reset-time extraction, #17 security baseline

## Summary

The hard part is not normalization; it is that every harness exposes quota
through a different mixture of public API, undocumented machine-readable
endpoint, CLI protocol, interactive terminal screen, local cache, and passive
failure text. The research strongly supports Metewright's harness-local probe
model: credentials already exist on the machine that owns them, while the
service receives only sanitized measurements.

Recommended v1 supported set:

1. **Claude Code / Anthropic subscription** — local OAuth token →
   `GET https://api.anthropic.com/api/oauth/usage`, with fresh Claude-managed
   cache as a zero-network fallback.
2. **Codex CLI / ChatGPT subscription** — spawn `codex app-server` and call
   JSON-RPC `account/rateLimits/read`.
3. **GitHub Copilot CLI / Copilot subscription** — existing GitHub token →
   `GET https://api.github.com/copilot_internal/user`, with interactive
   `/usage` scraping only as a fallback.

Fast-follow candidates are **OpenCode Go** and **Z.AI**, because both have
relatively direct usage endpoints. OpenCode Go's endpoint must be verified
against production before implementation; Z.AI's Authorization header variant
must likewise be fixture-tested. Antigravity is valuable but should follow
after the probe framework proves version/feature detection, because its quota
API is multi-step and backend selection has changed across CLI versions.

## Collection tiers

The original tier model is sound, but “official API” needs one refinement:
several useful endpoints are machine-readable and used by the vendor's own
client, yet undocumented and not a stable public contract.

| Tier | Meaning | Examples | Operational posture |
|---|---|---|---|
| 1 | Public/documented API | Z.AI monitor endpoint; Devin enterprise consumption API | Prefer when it represents seat quota |
| 1i | Internal machine-readable API used by the vendor client | Claude OAuth usage, Copilot internal user, Cursor usage summary, Grok billing | Use read-only, pin/feature-detect response shape, expect breakage |
| 2 | Machine-readable CLI protocol/output | Codex app-server JSON-RPC | Prefer over scraping; version and capability probe |
| 3 | Interactive-screen scraping | tmux/PTY driving `/usage` panels | Fallback only; never v1 primary when a machine-readable path exists |
| 4 | Passive observation | Harness failures, rate-limit text, stream events | Always valuable, especially for exhaustion truth and reset extraction |
| 5 | Manual attestation | Operator marks a seat exhausted/available | Explicit, expiring evidence; not a permanent override |

Metewright's provenance enum currently compresses tiers 1/1i into
`official-api` and `probe`. For v1 this is acceptable if `provenance.detail`
records the actual endpoint/protocol. A later schema revision may need a more
explicit provenance taxonomy.

## Per-harness/provider matrix

| Harness / provider | Best known method | Tier | Probe cost | Reset-time availability | Credential requirements | v1 disposition |
|---|---|---:|---|---|---|---|
| **Claude Code / Anthropic subscription** | Read existing local OAuth access token and call `GET https://api.anthropic.com/api/oauth/usage` with bearer auth and OAuth beta header. Read fresh `~/.claude.json` cached usage as fallback. | 1i, cache fallback | Non-generative HTTP read; zero model quota cost. Avoid Messages API header probes because even minimal generation has non-zero cost and can keep windows active. | Strong: 5-hour and 7-day utilization plus reset timestamps; model-scoped weekly limits may also appear. | Harness-local Claude OAuth token in `.credentials.json`, platform keychain, or config-dir-specific credential location. Do not refresh or copy it in v1. | **v1 primary** |
| **Codex CLI / ChatGPT subscription** | Spawn `codex app-server` over stdio, initialize JSON-RPC, call `account/rateLimits/read`; classify windows by `windowDurationMins`, not slot names. | 2 | Non-generative backend read. Poll gently; it still crosses the network. | Strong: primary/secondary windows include used percent and reset times. 5-hour reset may be unanchored until use. | Existing ChatGPT login in Codex home. API-key-only auth is insufficient for subscription limits. | **v1 primary** |
| **Copilot CLI / GitHub Copilot** | Call `GET https://api.github.com/copilot_internal/user` with the existing GitHub/Copilot user token. Parse `quota_snapshots` and `quota_reset_date_utc`. | 1i; `/usage` scraping fallback is 3 | Non-generative HTTP read. | Stronger than older research suggested: internal response includes monthly reset timestamp. `/usage` screen may omit reset, but monthly reset is computable as 00:00 UTC on the first of the month. | Existing GitHub OAuth token visible to the harness environment (`GH_TOKEN`, `GITHUB_TOKEN`, Copilot config, or `gh auth token` where permitted). Never log response bodies because they contain account metadata. | **v1 primary, with endpoint-shape monitoring** |
| **Muse Code / Meta subscription** | Run Muse CLI 1.4.13+ `muse usage --json`, after version/help gating because older builds may treat unknown subcommands as prompts. | 2 | Non-generative local CLI read; zero model quota cost. Never use a `muse exec` fallback in v1 because it can consume quota. | Strong for subscription windows: five-hour and weekly used percentages plus reset timestamps. Exact denominators, contributor mode, billing renewal, and PAYG balance are not exposed. | Existing Muse CLI login remains harness-local. `META_API_KEY` PAYG auth has no subscription allowance and must remain unknown rather than fake quota. | **implemented provider-specific probe** |
| **Antigravity / Google model pools** | Read local OAuth token, call Cloud Code internal APIs: first `loadCodeAssist`, then `retrieveUserQuotaSummary`; query the backend used by the installed CLI version. PTY `/usage` fallback. | 1i; fallback 3 | Non-generative internal reads. PTY fallback is safe only on versions where `/usage` is a real panel; older versions may treat input as a prompt. | Strong when backend answers: model-group 5-hour and weekly quotas with reset information. | `agy` OAuth token under Gemini/Antigravity config. Refreshing Google's OAuth token may require client credentials extracted from the installed CLI; v1 should not refresh. | **fast-follow / likely v1.1** |
| **Gemini CLI** | Similar Cloud Code OAuth path, but the CLI is retired/deprecated in current tooling and token recreation may be impossible. | 1i | Non-generative if token valid. | Partial to strong when endpoint answers. | `~/.gemini/oauth_creds.json`; often expired. | **do not prioritize** |
| **Cursor** | Read local Cursor CLI/Desktop credential and call internal usage summary endpoint (`cursor.com/api/usage-summary` in prior art). Desktop state may live in VS Code-style SQLite storage. | 1i | Non-generative HTTP read. | Monthly/billing-cycle reset; renewal date must be calculated from billing cycle data, not a fixed 30-day interval. | Cursor CLI auth file or Desktop global-storage SQLite. Do not read refresh tokens. | **fast-follow** |
| **Grok CLI / SuperGrok** | Read `grok login` session and call `GET https://cli-chat-proxy.grok.com/v1/billing?format=credits` (plus settings/billing variants for unified billing). | 1i | Non-generative HTTP read. | Weekly or monthly period start/end is returned depending on billing shape. | `~/.grok/auth.json` or profile-specific Grok config. Token refresh belongs to Grok CLI in v1. | **fast-follow** |
| **OpenCode Go** | `GET https://opencode.ai/zen/go/v1/usage` with the OpenCode Go key already written by `/connect` or native OpenCode credential store. The endpoint is reported by merged OpenCode prior art but is not prominently documented with the public Go limits and must be live-verified before implementation. | 1i/reported | Non-generative HTTP read. | Strong: rolling 5-hour, weekly Monday 00:00 UTC, and monthly paid-period windows. | OpenCode Go key in OpenCode local auth/database or explicit environment/config reference. | **fast-follow after endpoint verification** |
| **OpenCode Zen** | Console billing status can expose prepaid credit balance, but this is a balance, not subscription window quota. | 1/1i | Non-generative. | No quota reset semantics; do not fabricate them. | Console OAuth session or explicit token. | **track later as cost/balance capacity, not v1 quota** |
| **Z.AI / GLM Coding Plan** | `GET {api.z.ai or open.bigmodel.cn}/api/monitor/usage/quota/limit`; response limits identify 5-hour, weekly, and monthly/MCP budgets. | 1 | Non-generative HTTP read. | Strong: `nextResetTime` is present in millisecond epoch form. | Plan API key. Prior art disagrees on raw key vs `Bearer` prefix in the `Authorization` header; implementation must fixture-test both documented/community variants and preserve exact behavior per host. | **fast-follow** |
| **Devin CLI/app** | Internal Connect RPC `SeatManagementService/GetUserStatus` using local Devin session token. Public v3 enterprise consumption APIs are org-level and do not replace seat quota. | 1i | Non-generative RPC read. | Daily/weekly reset times when included; some plans hide daily quota. | `devin auth login` credentials or desktop app state. | **fast-follow / lower priority** |
| **Kimi, MiniMax, OpenRouter, Synthetic.new** | Prior art shows direct key-based quota/balance endpoints. | 1/1i | Usually non-generative. | Varies; often balance or monthly quota rather than subscription windows. | Explicit API keys. | **post-MVP unless needed by users** |

## Prior-art findings

### `cclimits` (`cruzanstx/cclimits`, MIT; also `acrdlph/cclimits`, MIT)

Useful for endpoint and credential-location inventory. It demonstrates:

- Claude's OAuth usage endpoint and Claude-managed local usage cache.
- Multi-account Claude discovery through separate config directories.
- Codex app-server usage probing.
- Gemini/Antigravity OAuth token locations and refresh complexity.
- JSON output and cache-first status use.

Important caution: token auto-refresh can mutate shared harness credential
state. Metewright v1 probes should be read-only and emit `auth_expired` when
the harness-owned token is expired rather than racing the official CLI.

### `agent-usage` (`kitsuyui/agent-usage`, MIT)

Closest architectural prior art. It demonstrates:

- Codex machine-readable collection without starting a conversation.
- Disposable tmux sessions for interactive `/usage` screens.
- Copilot reset-time computation when the screen lacks one.
- Time-series storage, collector health, stable failure codes, and CLI version
  capture.
- HTTP/MCP access to collected history.

Metewright should reuse the architectural lessons, not the implementation:
collector health and version capture belong in probe output, while screen
scraping remains a fallback.

### `OpenQuota` (`deviffyy/OpenQuota`, MIT)

Broadest provider matrix found. Useful for reverse-engineered endpoint details
across Cursor, Copilot, Antigravity, Devin, Grok, OpenCode, Z.AI, Kimi, and
MiniMax. It also reinforces a data-model lesson: quota windows, prepaid
balances, token history, and estimated spend are different capacity classes
and must not be collapsed into one percentage.

### `quota-balancer` (`pasekahq/quota-balancer`, AGPL-3.0)

Validates the core pre-flight allocation problem: quota numbers already appear
in streams orchestrators read, and lease/reserve behavior matters when many
parallel workers compete for the same last few percent. Its gateway mode is not
a fit for Metewright's boundary because it can hold credentials and carry model
traffic. Because it is AGPL-licensed, treat it as conceptual prior art only;
do not copy implementation.

### `aiuse` (`djbclark/aiuse`, MIT)

Useful as a composition layer rather than a probe implementation. It combines
multiple installed collectors, cross-checks disagreement, separates prepaid
balances from reset-based quota, and ranks what to use before reset. The
disagreement surfacing lesson aligns with Metewright's conflict-to-unknown
rule.

## Design decisions validated

### 1. Harness-local probes are necessary

Every strong collection path depends on harness-local authentication state:
OAuth tokens, CLI auth files, desktop credential stores, app-server processes,
or cookies. Centralizing those credentials would make Metewright exactly the
credential store it must never become. Probes must therefore run beside the
harness and emit sanitized observations only.

### 2. Read-only beats clever refresh in v1

Several prior-art tools refresh expired OAuth tokens. That introduces mutation,
rotation, locking, and platform-specific keychain behavior. Metewright v1
should:

- use only unexpired harness-managed access tokens;
- never write credential files or keychains;
- emit `auth_expired` when credentials are absent/expired;
- tell the operator to refresh through the official harness login flow.

This slightly reduces availability but removes a large class of destructive or
racing behavior.

### 3. No generative probes in v1

Anthropic Messages API responses can expose unified rate-limit headers, but a
probe that sends even a minimal completion consumes some quota and counts as
activity. Interactive PTY probing can have the same problem on older harness
versions. Collection must prefer non-generative reads. Generative probing, if
ever added, requires explicit operator opt-in per seat.

### 4. Reset extraction remains separate

A probe can return structured reset timestamps. Passive failure text may also
say “resets at …”. Those are different evidence paths. The failure taxonomy
classifies *why* a failure happened; reset extraction (#10) parses temporal
evidence. Do not encode reset parsing as a failure class.

### 5. Balances are not windows

Copilot AI credits, OpenCode Zen balance, API prepaid balances, and overage
credits are capacity, but not always quota windows. If no reset semantics are
known, represent the value as a balance-like signal with null reset rather
than inventing a monthly or rolling window.

### 6. Internal endpoints need versioned, fixture-tested adapters

Most high-value endpoints are internal. Probe implementations should record:

- harness version;
- endpoint/protocol used;
- response shape version or feature-detection result;
- auth source category, never the credential;
- sanitized error class.

Fixtures should use sanitized recorded responses. Live probes should be small,
read-only, cached for tens of seconds, and rate-limited.

## Collector implementation implications for #16

Build the first collector framework around these probe types:

1. `claude-code-usage-probe`
   - inputs: config dir/seat label, optional Claude config path;
   - methods: OAuth usage endpoint, fresh cache fallback;
   - output: `quota_usage` observations for rolling 5-hour and 7-day windows.

2. `codex-appserver-probe`
   - inputs: Codex binary path/home/seat label;
   - method: newline-delimited JSON-RPC initialize + `account/rateLimits/read`;
   - output: window-duration-classified quota observations.

3. `copilot-internal-user-probe`
   - inputs: token reference/environment name/seat label;
   - method: internal user endpoint;
   - output: monthly premium/chat/completion quota observations with explicit
     reset timestamp.

The common probe runner should enforce timeouts, output size limits, secret
redaction, probe version stamping, and schema validation before ingestion.
Interactive scraping is explicitly out of the first implementation slice.

## Sources

Primary and prior-art references consulted 2026-12-03:

- Claude OAuth usage details: <https://github.com/unitcraft/claude-limits>, <https://github.com/cruzanstx/cclimits>
- Codex app-server API: <https://github.com/openai/codex/pull/5302>, <https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/src/protocol/v2/account.rs>
- Copilot billing/docs: <https://docs.github.com/en/copilot/concepts/billing-and-usage/individuals/billing>, <https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/monitor-ai-usage>
- Copilot internal endpoint research: <https://github.com/sortie-ai/sortie/blob/main/docs/copilot-adapter-notes.md>
- Agent-usage architecture: <https://github.com/kitsuyui/agent-usage>
- Broad provider matrix: <https://github.com/deviffyy/OpenQuota>
- Quota-balancer design: <https://github.com/pasekahq/quota-balancer>
- aiuse composition/cross-checking: <https://github.com/djbclark/aiuse>
- Antigravity `/usage`: <https://antigravity.google/docs/cli/commands/usage/>
- OpenCode Go limits: <https://opencode.ai/docs/console/go>
- Z.AI usage plugin/monitor endpoint: <https://docs.z.ai/devpack/extension/usage-query-plugin>
- Devin provider notes: <https://github.com/deviffyy/OpenQuota/blob/main/docs/providers/devin.md>
