# Operations: running the collector as a service

The collector is only monitoring if it runs unattended. `metewright monitor`
is the long-running mode; `scripts/install-service.sh` supervises it with a
systemd **user** unit (no sudo, state confined to `~/.metewright/`). For the
`/v1` API + dashboard side (`metewright serve`), the parallel unit is
`metewright-serve.service` — see [`docs/serve-runbook.md`](serve-runbook.md).

## Config precedence

Every command reads its config from, in order:

1. `--config PATH` (explicit flag)
2. `$MW_CONFIG` (environment)
3. `~/.metewright/config.json` (default; a missing default is an empty config)

`metewright init` writes a starter config at the default path; the
`ai-subscriptions.json` example under `examples/config/` is a fuller seat set.

## Install

```sh
# prerequisites: metewright on PATH, a config file at the default path or $MW_CONFIG
scripts/install-service.sh
```

The script renders `packaging/metewright-collector.service` into
`~/.config/systemd/user/`, then `systemctl --user enable --now`s it. Overrides
are environment variables — see the script header (`METEWRIGHT`, `MW_CONFIG`,
`MW_DB`, `INTERVAL_SECONDS`, `HEALTH_FILE`). `--print` renders without
installing; `--uninstall` disables and removes the unit.

If the host has no `systemd --user` manager (e.g. a detached SSH session
without a PAM user session), the script exits 2 with an explanation; use cron
or run `metewright monitor` under your own supervisor instead.

## Operate

```sh
systemctl --user status metewright-collector   # unit state
journalctl --user -u metewright-collector -f   # logs (stderr diagnostics)
cat ~/.metewright/monitor-health.json          # liveness file
systemctl --user stop metewright-collector     # graceful drain: finishes the
                                             # in-flight probe, then exits
```

## Lifecycle semantics

- **Graceful drain**: SIGTERM/SIGINT finishes the in-flight probe, writes the
  final cycle summary, and exits 0. `TimeoutStopSec=30` bounds the drain.
- **Failure backoff**: a cycle where *every* probe errors doubles the next
  sleep (interval × 2^n, capped at ×16). A partially-successful cycle resets
  the multiplier — a dead seat cannot hot-loop the service.
- **Live seat/probe config**: the monitor re-reads the operator config each
  cycle, so probe-binding edits written through `PUT /v1/config` are picked up
  without restarting the collector. Registry-disabled seats are filtered out
  on every cycle and re-enabled seats resume on a later cycle. An invalid
  manual edit keeps the last valid config and is logged; a deliberately empty
  cycle (for example, every configured seat disabled, or a fresh install before
  the dashboard writes its first binding) is idle rather than a probe failure.
  Idle cycles are explicit in logs and `configured_tasks: 0` health instead of
  being disguised as successful collection.
- **Restart policy**: `Restart=on-failure`, `RestartSec=30`,
  `StartLimitIntervalSec=300`/`StartLimitBurst=5` — bounded restarts only.
- **Liveness**: `--health-file` is rewritten atomically each cycle with
  `last_cycle_at`, `last_success_at`, `consecutive_failure_cycles`,
  `configured_tasks`, and per-cycle ok/error counts — a watchdog can alert on
  staleness or a rising failure count. Each cycle also logs a one-line summary
  to stderr (journald) and is wrapped in an OTel span when OTLP export is configured.
- **Ship backlog**: the same health file carries a `ship` block —
  `journal_depth` (total observations journaled), `shipped_sequence` (the
  high-water mark the sink has acknowledged), and `backlog`
  (`journal_depth - shipped_sequence`, floored at 0). A watchdog should alert
  on a growing `backlog` — the ship path is failing or falling behind.

## Shipping observations

`metewright ship` drains the local journal to a central ingest endpoint. The
sink list resolves in order: repeated `--endpoint` flags, then
`ship.endpoints` (a list), then the singular `ship.endpoint` in config:

```json
"ship": {
  "endpoints": [
    "http://100.100.250.70:8741/v1/observations",
    "http://standby.example:8741/v1/observations"
  ],
  "batch_size": 200
}
```

`MW_SHIP_TOKEN` (or `ship.token`) is sent as the bearer token when set.

Members are tried in order; a `leader_url` in a redirect response is followed
(capped at 3 hops). Transient failures (5xx, transport errors) retry per batch
with capped exponential backoff (~15s ceiling, 4 attempts) before the run
fails — one dead member never blocks shipping to the rest. A total failure
reports `failed_members` and `attempts` and leaves the cursor unadvanced, so
the next run re-sends the same idempotency keys (safe to re-run).

## Telemetry & diagnostics

Diagnostics are designed to work with **stderr alone** — no collector required.

- **Logging**: stderr at INFO by default (`MW_LOG_LEVEL=DEBUG` or `-v` for
  DEBUG). stdout always stays pure JSON. Under the collector unit, stderr
  lands in journald; `metewright serve` run by hand writes to its own
  stderr (e.g. `nohup ... >> ~/.metewright/serve.log`).
- **Per-request lines**: every HTTP request logs
  `METHOD path -> status in N ms` (logger `metewright.server`) — enough to
  spot slow endpoints and correlate failures without a tracer.
- **Crash path**: an unhandled exception in a request handler logs the full
  traceback (`unhandled error in METHOD path`) and answers
  `500 {"error":"internal_error"}` instead of silently dropping the
  connection. Client disconnects log a warning, not a crash.
- **Perf signals**: `status_document` logs seats/derivation time at DEBUG;
  `collect.cycle` and `ship.endpoint` carry durations on their spans and
  INFO summaries.
- **OpenTelemetry**: spans exist for `cli.<command>`, `http.request`
  (method/path/status/duration), `collect.cycle` (task/ok/error counts,
  duration), `probe.collect` (probe/discovery/result), `ship.endpoint`
  (status/shipped/duration), `monitor` internals. Export when
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set (OTLP/HTTP) or `MW_OTEL_CONSOLE=1`
  for local debugging; either way every span end is also logged at DEBUG.
- **Validate**: `python scripts/validate_telemetry.py` and
  `pytest tests/test_server_telemetry.py`.

## Seat-auth loop

A seat whose credentials lapse reports `seat_state: expired`, which the
control plane turns into a `seat-auth` remediation task (one open task per
seat identity). The fix is human: re-run the provider's login — hints per
provider live in the remediation task / `SEAT_REMEDIATION_HINTS`
(underwright). While expired the seat is gated out of dispatch; the task
closes automatically with evidence once the seat reports anything else.
Re-auth loops (expired → re-login → expired) usually mean the provider revoked
the session again — check `metewright history --seat <seat>` for the failure
class before re-authenticating.

## Canary cost note

`metewright canary` runs real functional calls; billing-classed probes need
`"canary": true` in their config probe options plus a per-day cap
(`--max-per-day`, default 3). **qoder**: the canary micro-prompt itself
consumes plan credits on every call, so `qoder-usage-probe` is billing-classed
— it is refused without `"canary": true` and stays capped by
`canary_max_calls_per_day`/`--max-per-day` when opted in. Separately, the
free/default model tier can be exhausted while `Efficient`/`MiniMax-M4` still
work — the usage probe already falls back across `--list-models`, but a canary
pinned to the default tier reports a false `expired`. Check `working_model` in
the seat's latest observation before treating a qoder canary failure as an
auth problem.
