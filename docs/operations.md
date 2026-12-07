# Operations: running the collector as a service

The collector is only monitoring if it runs unattended. `metewright monitor`
is the long-running mode; `scripts/install-service.sh` supervises it with a
systemd **user** unit (no sudo, state confined to `~/.metewright/`).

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
- **Restart policy**: `Restart=on-failure`, `RestartSec=30`,
  `StartLimitIntervalSec=300`/`StartLimitBurst=5` — bounded restarts only.
- **Liveness**: `--health-file` is rewritten atomically each cycle with
  `last_cycle_at`, `last_success_at`, `consecutive_failure_cycles`, and
  per-cycle ok/error counts — a watchdog can alert on staleness or a rising
  failure count. Each cycle also logs a one-line summary to stderr (journald)
  and is wrapped in an OTel span when OTLP export is configured.
