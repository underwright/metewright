# Operator quickstart

Metewright is packaged as a versioned Python CLI/service. The supported operator installation path is
**pipx**, which isolates the `metewright` console script and its Python dependencies from the host Python
environment. Containers, npm shims, and system packages are intentionally not part of the v1 distribution
surface.

## Install

Install the released package from PyPI:

```bash
pipx install metewright
metewright --version
```

Or a tagged release directly from GitHub:

```bash
pipx install 'git+https://github.com/underwright/metewright.git@v0.1.0'
```

In Node-centric environments, `npx metewright` (npm package
[`metewright`](https://www.npmjs.com/package/metewright), source in `packaging/npm`) delegates to a
real install and auto-installs via pipx when needed.

For a development checkout instead of a tagged release, use:

```bash
python -m pip install -r requirements-dev.txt
```

## Upgrade

Upgrade to an explicit version tag rather than floating on `main`:

```bash
pipx upgrade metewright   # only when the originally installed ref is upgradeable
```

or reinstall the desired tag:

```bash
pipx uninstall metewright
pipx install 'metewright==0.1.0'   # or a git ref for a pre-release
```

The SQLite observation journal is local operator data. Before upgrading, keep the existing
`~/.metewright/metewright.db`; the service reopens it in place. Downgrades are not guaranteed once future
schema migrations exist.

## Initialize local-first configuration

```bash
metewright init
cat ~/.metewright/config.json
```

The generated config is local-first, contains one example Claude seat, and contains **no credentials**.
`config_ref` values are opaque references to harness-local probe configuration, not secret material. Edit
provider/account/seat labels for your fleet, or pass a different config path with `--config`. Existing
configuration is not overwritten unless `--force` is explicit.

## Run and query the service

The default database is `~/.metewright/metewright.db` and the default config path is
`~/.metewright/config.json`.

```bash
metewright status
metewright serve --host 127.0.0.1 --port 8780
```

In another terminal:

```bash
curl 'http://127.0.0.1:8780/v1/status'
curl 'http://127.0.0.1:8780/v1/availability?provider=claude&seat=primary'
```

Open `http://127.0.0.1:8780/` for the dependency-free fleet dashboard. It shows state, reset
countdowns, freshness/provenance, burn-rate inference, and manual attestation controls.

Initially the fleet is empty of evidence, so availability is explicitly `unknown` rather than fabricated
availability.

## Ingest a manual observation

Manual operator attestation is useful before harness probes are deployed:

```bash
metewright attest \
  --provider claude \
  --account work \
  --seat primary \
  --state available \
  --reason 'operator smoke test'

metewright availability --provider claude --seat primary
```

The answer should be fresh while the attestation is within its staleness window and should show
`manual` provenance. For a real seat, prefer the replayable/live probe loop in
[`docs/mvp-validation-runbook.md`](mvp-validation-runbook.md).

Use-it-or-lose-it credit grants can be attested with the dedicated signal type. `expires_at` is when
unspent credit evaporates; it is not a quota reset, and omitting it leaves expiry explicitly unknown
rather than implying rollover:

```bash
metewright attest   --provider qoder   --account work   --seat primary   --signal-type credit_balance   --remaining 120   --expires-at 2027-01-15T00:00:00Z   --pool signup_bonus   --unit credits
```

## Monitor subscription quotas

Configure one or more seats with probe definitions in `~/.metewright/config.json`:

```json
{
  "schema_version": "metewright.config.v1",
  "seats": [
    {
      "provider": "claude",
      "account": "work",
      "seat": "primary",
      "node": "my-machine",
      "harness": "claude-code",
      "probes": [{"name": "claude-code-usage-probe"}]
    },
    {
      "provider": "codex",
      "account": "work",
      "seat": "primary",
      "node": "my-machine",
      "harness": "codex-cli",
      "probes": [{"name": "codex-appserver-probe"}]
    },
    {
      "provider": "github-copilot",
      "account": "work",
      "seat": "primary",
      "node": "my-machine",
      "harness": "copilot-cli",
      "probes": [{"name": "copilot-internal-user-probe"}]
    }
  ]
}
```

Then collect and view status:

```bash
metewright monitor --config ~/.metewright/config.json --db ~/.metewright/metewright.db
# continuous polling:
metewright monitor --config ~/.metewright/config.json --db ~/.metewright/metewright.db --iterations 0 --interval-seconds 300
```

Use `metewright collect --from-config ...` when you only want collection, or
`metewright status` / `metewright serve` to inspect the derived availability,
reset times, and exhaustion prediction. Probe options are allowlisted and
secret-like keys fail fast.

## Security boundary

Loopback is the default. Do not bind the service beyond loopback merely because agents run on multiple
machines. Remote deployment requires the explicit TLS-terminating-proxy and bearer-credential posture in
[`docs/security-privacy-baseline.md`](security-privacy-baseline.md). Never place OAuth tokens, API keys,
cookies, or other credentials in `metewright.config.v1`; invalid secret-like config keys fail fast.

## Validate the packaging path

From a development checkout:

```bash
python scripts/validate_packaging.py
```

The harness builds a wheel, installs it into a clean virtual environment, runs `metewright serve` and
`metewright status`, proves the empty-evidence → manual-observation availability flow, and checks that an
invalid secret-bearing config exits non-zero with an actionable error.
