# MVP end-to-end validation runbook

This runbook proves the phase-1 loop for one seat and one harness:

```text
collection → observation journal → derived snapshot → CLI availability answer → HTTP availability answer
```

The initial provider/harness is **Claude Code through `claude-code-usage-probe`**, selected by the
collection research spike because it is non-generative, reset-aware, harness-local, and uses the
harness's existing OAuth credential without making Metewright a credential store.

## One-command replayable validation

From a development checkout with dependencies installed:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python scripts/validate_mvp_e2e.py
```

The command exits non-zero unless every case passes. It covers:

- replayable collection through `claude-code-usage-probe` using
  `examples/probes/claude/recorded-usage-response.json`;
- three normalized quota-window observations plus collector-health metadata in the journal;
- fresh `available` CLI output with probe provenance, node/harness topology, reset metadata, and freshness;
- equivalent `GET /v1/availability` output from the HTTP service;
- fleet `metewright status` output using the same derivation;
- manual exhaustion with a future reset;
- passed-reset evidence resolving to explicit `unknown`, never fabricated availability;
- stale and absent evidence remaining visible but not fresh;
- malformed and unsupported observation rejection.

The recorded usage payload is a **replayable fixture**. It does not contact Anthropic and does not use
a credential. Before collection, the validation copies it into a temporary file and rewrites only the
reset timestamps relative to the current test clock. Utilization values and response shape remain from
the recorded payload, while reset/freshness behavior is deterministic instead of depending on a stale
historical timestamp.

## Live-credential-dependent validation

Live collection is **live-credential-dependent** and is not required for CI. Run it only on a machine
where Claude Code is already authenticated and where you are authorized to read the local harness state:

```bash
metewright collect \
  --db ~/.metewright/metewright.db \
  --probe claude-code-usage-probe \
  --provider claude \
  --account work \
  --seat primary \
  --node "$(hostname)" \
  --harness claude-code \
  --stale-seconds 900
```

Then inspect the same availability answer through either surface:

```bash
metewright availability --db ~/.metewright/metewright.db --provider claude --seat primary
metewright status --db ~/.metewright/metewright.db
```

or through HTTP:

```bash
metewright serve --db ~/.metewright/metewright.db --host 127.0.0.1 --port 8780
curl 'http://127.0.0.1:8780/v1/availability?provider=claude&seat=primary'
```

Use an `--account` query/flag when the same provider/seat label exists on multiple accounts. Omit the
`--claude-recorded-response` flag for live collection. Do not copy `.credentials.json` into the service,
config, fixtures, issue reports, or validation output. Expired credentials must be refreshed through
Claude Code itself; Metewright records `auth_expired` evidence instead.

## Interpreting the answer

- `snapshot.state.value` is the deterministic derived state: `available`, `constrained`, `exhausted`,
  `expired`, `disabled`, or `unknown`.
- `snapshot.state.provenance` identifies the evidence source. `inferred` provenance means derivation
  produced unknown because evidence was absent, stale, or conflicting.
- `freshness.fresh` and `freshness.stale` are mandatory trust signals. A stale answer is evidence about
  what was last observed, not a fresh current-state decision.
- Multiple Claude windows (session, weekly, model-scoped weekly) remain separate quota signals. If the
  freshest strongest evidence disagrees about state, the v1 contract resolves conservatively to `unknown`.
- A passed reset invalidates exhausted/constrained evidence but does not prove availability; absence of
  newer positive evidence remains `unknown`.

## Remote operation

For multi-machine operation, first follow `docs/security-privacy-baseline.md`. Non-loopback binding is
refused by default; remote reads/writes require explicit TLS-terminating-proxy deployment and bearer
credentials supplied through environment variables. The MVP validation itself uses loopback and therefore
does not require service bearer credentials.
