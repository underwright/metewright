# Using Metewright with Underwright

Metewright provides capacity/quota evidence. Underwright remains the orchestrator and launch gate (node policy, fresh harness attestation, dispatch).

## Ready now

These surfaces are implemented and validated:

- `metewright agents-status [--json] [--strict]` — required `harness@node` list → per-agent `metewright.agents-status.v1` readiness; `POST /v1/agents/status`; MCP `agents_status`.
- `metewright quotas [--json]` — current quota per window (`metewright.quotas.v1`), including freshness and reset evidence.
- `metewright history [--json]` — append-only timestamped readings (`metewright.history.v1`) for time-series/correlation (`captured_at` = when ingested, `observed_at` = source observation time).
- `metewright status [--json]` / `metewright availability ...` — derived seat state with explicit freshness/provenance.
- `metewright serve` — local `/v1` JSON API and dashboard (read-only evidence).
- MCP stdio: `quota_status`, `quota_forecast`, `agents_status`, `report_quota_observation`, `pick_capacity`, `current_quotas`, `collect_now`.
- Storage: SQLite default, or Postgres with table prefix for shared-DB coexistence.

### Collect and inspect

```bash
metewright collect --config ~/.metewright/config.json --db ~/.metewright/metewright.db
metewright quotas  --config ~/.metewright/config.json --db ~/.metewright/metewright.db --json
metewright history --config ~/.metewright/config.json --db ~/.metewright/metewright.db --provider codex --seat primary --since 2026-12-01T00:00:00Z
```

### Shared DB (coexistence)

```json
{
  "store": {
    "backend": "postgres",
    "dsn": "postgresql://user:pass@host:5432/underwright",
    "table_prefix": "metewright_"
  }
}
```

Or SQLite with an explicit path/prefix. Metewright table names are prefixed (`metewright_*` by default) and safe to colocate with Underwright tables.

## How Underwright can consume it today

### Discovering monitored subscriptions

Each monitored subscription is a **seat** — a `provider`/`account`/`seat`
identity (account defaults to `default`). To enumerate them:

- `GET /v1/seats` (`metewright.seats.v1`) — every configured *and* observed
  seat with current `state`, `reset_at`, per-window detail, freshness,
  provenance, and `latest_observed_at`. This is the live list.
- `GET /v1/config` (`metewright.config-document.v1`) — the raw operator
  config; `config.seats[]` shows what is *configured* to be monitored,
  including each seat's `node`, `harness`, and `probes[]` bindings. Read-gated.
- `GET /v1/status` — compact fleet rows (same identities + derived state).
- `GET /v1/probes` (`metewright.probes.v1`) — the provider/probe inventory;
  which harnesses have collectors, not which seats exist, plus source-trust
  `support_class`/`verified_at` labels (`docs/source-trust.md`).
- CLI: `metewright status` / `metewright probes`; MCP: `quota_status()`,
  `current_quotas()`.

The `harness` and `node` fields on a seat in `config.seats[]` are the join
key to Underwright's `harness@node` targets; a seat with observations but no
config entry was observed without being configured (e.g. shipped in or
attested).

Use Metewright as read-only evidence alongside Underwright's existing gate:

1. Map Underwright agent target `harness@node` to Metewright identity (`provider`, optional `account`, `seat`).
2. Read `quotas`/`status` JSON for that identity.
3. Treat as launchable only when evidence is fresh and state is not exhausted/blocked; stale/conflicting/missing evidence => not launchable (`unknown`).
4. Use `reset_at` for backoff/scheduling hints; keep Underwright's own node attestation (`fresh ready harness capability + node policy`) authoritative.

This preserves Metewright's rule: unknown/stale evidence is explicit, never silently treated as usable.

## Required-agent status contract

Canonical required-agent key: `harness@node`. Each item maps to a Metewright seat: `provider` defaults to the harness, `seat` defaults to `default`, `account` is optional.

Input: explicit required list (file/args), e.g.:

```json
{
  "required": [
    {
      "agent_id": "codex@dev-eastus2",
      "node": "dev-eastus2",
      "harness": "codex",
      "provider": "codex",
      "account": "work",
      "seat": "primary"
    }
  ]
}
```

```bash
metewright agents-status --required-file required.json --json
metewright agents-status --agent codex@dev-eastus2=codex/work/primary --strict
```

Output: `metewright.agents-status.v1` with per-agent `status`, `launchable`, `reasons[]`, freshness/provenance, `reset_at`, and all quota windows. Missing/stale/conflicting evidence is explicit and non-launchable.

Surfaces: `metewright agents-status --required-file ... [--json] [--strict]`, `POST /v1/agents/status`, MCP `agents_status`.

`constrained` (near limit) is `status=constrained, launchable=true` with a warning, matching Underwright's `quotaAllows` unless exhausted. Any exhausted window blocks the seat unless its reset time has already passed.

## Validation

```bash
.venv/bin/python -m pytest -q
python scripts/validate_agents_status.py
python scripts/validate_quotas_mvp.py
python scripts/validate_history.py
python scripts/validate_store_contract.py
python scripts/validate_store_backends.py
```
