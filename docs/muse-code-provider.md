# Muse Code provider research and probe

Issue: #14. This note records which Muse Code capacity facts are machine-readable,
which remain manual-only or unsupported, and how Metewright maps them without
claiming more certainty than Meta exposes.

## Sources checked

- Meta's official Muse Code subscription documentation: subscriptions are flat-rate,
  have four tiers (Everyday, High, Power, Maximum), and enforce separate five-hour
  and weekly allowances independent of the monthly billing cycle.
- Meta's authentication/billing documentation: Muse Code can use a browser/subscription
  credential or `META_API_KEY`; additional Meta Model API keys are pay-as-you-go.
- Meta's pricing/rate-limit documentation: pay-as-you-go rate limits are team/model
  RPM/TPM ceilings, not subscription-window quota.
- Muse Code 1.4.13 changelog and independent implementer notes: `muse usage --json`
  reads subscription allowance without starting a model turn.
- Sanitized real output shape published by implementers of Muse quota readers:

```json
{
  "schemaVersion": 1,
  "allowance": {
    "tier": "Muse Code Everyday Usage",
    "window": {"usedPercent": 9, "resetsAtMs": 1793961242000},
    "weekly": {"usedPercent": 3, "resetsAtMs": 1794182400000},
    "asOfMs": 1793948472512,
    "source": "mint"
  },
  "reason": null,
  "hint": null
}
```

## Machine-readable versus manual-only fields

| Field | v1 source | Disposition |
|---|---|---|
| Five-hour used percent | `allowance.window.usedPercent` | Machine-readable |
| Five-hour reset time | `allowance.window.resetsAtMs` | Machine-readable when present; explicit null otherwise |
| Weekly used percent | `allowance.weekly.usedPercent` | Machine-readable |
| Weekly reset time | `allowance.weekly.resetsAtMs` | Machine-readable when present; explicit null otherwise |
| Subscription tier | `allowance.tier` | Machine-readable when allowance exists |
| Reading provenance | `allowance.source` | Machine-readable metadata, retained as a fact |
| Reading time | `allowance.asOfMs` | Machine-readable observation time |
| Exact prompt/token denominator | Not exposed; output is percent-only | Unknown; do not invent `limit` except the normalized percent scale |
| Contributor mode | `/settings` or run override; not present in usage JSON | Manual/unsupported in v1 |
| Monthly billing renewal | Accounts Center; not present in usage JSON | Manual/unsupported in v1 |
| PAYG balance or dollar budget | Meta billing surface; not subscription allowance | Unsupported in v1 quota probe |
| PAYG team RPM/TPM ceilings | Published static limits plus future rate-limit signals | Not represented as subscription windows |
| Organization-managed/zero-retention state | Account/settings surface; not present in usage JSON | Manual/unsupported in v1 |

## Probe behavior

`muse-usage-probe` runs the harness-local Muse CLI as:

```bash
muse usage --json
```

That command is non-generative on Muse Code 1.4.13 and newer. Older builds may
treat an unknown subcommand as a prompt, so the probe refuses to run `usage`
unless either:

1. the adjacent `.muse-version` file is at least `1.4.13`; or
2. `muse --help` lists a `usage` command.

Live invocation sets `MUSE_NO_AUTO_UPDATE=1`, `MUSE_LOGIN=0`, and
`MUSE_LAUNCHER_INSTALL=0` so a background poll does not self-update, start a
sign-in flow, or enter launcher installation mode. The CLI owns and uses its
existing local credential. Metewright does not read, copy, refresh, or persist
that credential.

The checked-in probe maps:

- `window` to `quota_usage` with unit `percent`, rolling `PT5H`, `limit_kind=five_hour`;
- `weekly` to `quota_usage` with unit `percent`, weekly `P7D`, `limit_kind=weekly`;
- `usedPercent` to `used` on the normalized 0–100 scale with `limit=100`;
- `resetsAtMs` to ISO-8601 `reset_at`, or explicit null when absent;
- `tier`, `source`, and `asOfMs` to sanitized fact/observation-time metadata;
  `asOfMs` also anchors the emitter-assigned freshness deadline so a cached older
  reading cannot pose as fresh.

`allowance: null` with `reason` such as `api_key` or `no_allowance` is **not**
treated as exhausted or expired: pay-as-you-go keys may have capacity, but not
subscription-window quota. The probe records a probe-provenance `seat_state` of
`unknown` instead. Unsupported schemas, malformed output, missing CLI support,
authentication failures, and timeouts produce failure evidence under the shared
taxonomy; they never synthesize availability.

The probe deliberately does **not** use a `muse exec` fallback. That fallback can
start a model turn and consume quota, violating the v1 non-generative probe rule.

## Underwright adapter requirements

The Underwright/Metewright integration should treat Muse as a normal logical
`(provider, account, seat)` capacity identity and preserve these semantics:

1. Consume five-hour and weekly windows independently; do not collapse them into
   one percentage.
2. Treat missing/reset-null fields and stale evidence as explicit unknowns.
3. Never infer pay-as-you-go dollar capacity from subscription percent data.
4. Never treat `allowance: null` on an API-key account as quota exhaustion.
5. Keep contributor mode, billing renewal, organization policy, and exact prompt
   denominators out of automated dispatch decisions until a reliable source exists.
6. Keep provider rate limits (RPM/TPM) as a separate future capacity class; they
   are not the five-hour or weekly subscription windows.
7. Use reset timestamps only as recovery hints, not guarantees; provider-side
   policy resets can occur independently of the normal cadence.

## Validation

The fixture-backed positive and negative executable contract is:

```bash
python scripts/validate_muse.py
```

It validates real-shape output mapping, explicit unknowns for no-subscription
accounts, unsupported-schema rejection, pre-1.4.13 prompt-safety, live-shaped CLI
environment isolation, and timeout behavior.

## References

Checked 2026-12-04:

- [Meta: Muse Code subscriptions](https://dev.meta.ai/docs/muse-code/subscriptions)
- [Meta: Muse Code authentication and billing](https://dev.meta.ai/docs/muse-code/auth)
- [Meta: pricing and rate limits](https://dev.meta.ai/docs/pricing-rate-limits)
- [Muse Code changelog](https://www.musemuse.dev/docs/muse-code/changelog)
- [Orca Muse quota integration notes](https://github.com/stablyai/orca/pull/38907)
- [CodexBar Muse provider notes](https://github.com/steipete/CodexBar/blob/main/docs/muse.md)
