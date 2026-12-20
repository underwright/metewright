# Serve runbook: the /v1 API + dashboard as a boot service

`metewright serve` is the operator-facing surface: the local `/v1` JSON API
(status, quotas, forecast, seats, history, annotations, collect, pick/lease,
operator config) plus the standalone dashboard, bound by default to
`http://127.0.0.1:8780/`. This runbook covers running it by hand, wiring it to
start automatically when the host boots, operating it, and validating the
setup. The collector side (`metewright monitor`) has its own doc:
[`docs/operations.md`](operations.md).

## What the service needs

- A `metewright` binary — pipx install (operator path, see
  [`docs/operator-quickstart.md`](operator-quickstart.md)) or a development
  checkout's `.venv/bin/metewright`.
- The observation journal — `--db`, default `~/.metewright/metewright.db`.
  Created on first write; an empty journal still serves (the fleet reads as
  unobserved).
- A config file — `--config`, `$MW_CONFIG`, or `~/.metewright/config.json`. A
  missing config is an *empty* config: the service still runs and seats can be
  registered via `PUT /v1/seats` or the dashboard's *Manage seats* view.
- Bind address — `--host`/`--port`, or `service.host`/`service.port` in the
  config. Defaults are `127.0.0.1:8780` (loopback only, no listener on LAN).

## Run it by hand

```sh
metewright serve                                # 127.0.0.1:8780, default config/db
metewright serve --port 9000 -v                 # explicit port, DEBUG logs
MW_CONFIG=/path/config.json metewright serve    # non-default config
```

Stop with `Ctrl-C`. Foreground logs go to stderr; under systemd they land in
the journal instead.

## Start automatically at boot (systemd user unit)

The supported path mirrors the collector's: a systemd **user** unit, no sudo,
state confined to `~/.metewright/`.

### Scripted install (preferred)

```sh
scripts/install-serve-service.sh
```

renders `packaging/metewright-serve.service` into
`~/.config/systemd/user/` and `systemctl --user enable --now`s it. Overrides
are environment variables — see the script header (`METEWRIGHT`, `MW_CONFIG`,
`MW_DB`, `HOST`, `PORT`). `--print` renders without installing;
`--uninstall` disables and removes the unit.

```sh
# development checkout (metewright not on PATH):
METEWRIGHT=$PWD/.venv/bin/metewright scripts/install-serve-service.sh
```

### One prerequisite: lingering

A user unit starts when the user's systemd manager starts — normally first
login. To start it **when the host boots, before anyone logs in**, the user
must linger:

```sh
sudo loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger    # expect Linger=yes
```

The install script warns when lingering is off. On WSL2 this also requires
`systemd=true` under `[boot]` in `/etc/wsl.conf`; check with
`systemctl is-system-running` (expect `running`).

### Manual equivalent (no script)

```sh
mkdir -p ~/.config/systemd/user
METEWRIGHT=/path/to/metewright \
  sed -e "s|@METEWRIGHT@|$METEWRIGHT|g" \
      -e "s|@MW_CONFIG@|$HOME/.metewright/config.json|g" \
      -e "s|@MW_DB@|$HOME/.metewright/metewright.db|g" \
      -e "s|@HOST@|127.0.0.1|g" \
      -e "s|@PORT@|8780|g" \
      packaging/metewright-serve.service \
      > ~/.config/systemd/user/metewright-serve.service
systemctl --user daemon-reload
systemctl --user enable --now metewright-serve.service
```

If the host has no `systemd --user` manager (detached SSH without a PAM
session), the script exits 2 — use cron `@reboot` or your own supervisor
instead.

## Operate

```sh
systemctl --user status metewright-serve   # unit state
journalctl --user -u metewright-serve -f   # logs: startup line + per-request timing
systemctl --user restart metewright-serve  # pick up a new binary/config edit
systemctl --user stop metewright-serve     # graceful stop
systemctl --user disable metewright-serve  # stop starting at boot
curl -s http://127.0.0.1:8780/v1/status | python -m json.tool   # fleet snapshot
```

Notes:

- **Cold first request**: the first `GET /` can take several seconds while the
  dashboard asset and derivation warm; subsequent requests are fast. Don't
  read a slow first response as a hang.
- **Memory scales with the live journal**: the store caches decoded observation
  payloads (immutable rows, keyed by sequence) so repeat reads stay fast on
  large journals, and the serving path caches per-seat derivation scans on top
  of them. Expect resident memory roughly proportional to journal size;
  `metewright prune` reclaims both. If the journal grows unbounded, retention
  is the lever — not a service restart.
- **Concurrent load**: the server is thread-per-connection. A slow endpoint
  (metrics over a large journal, history export) no longer blocks status,
  pick, or collector writes; heavy CPU endpoints still share the host's cores.
- **Restart policy**: `Restart=on-failure`, bounded by
  `StartLimitIntervalSec=300`/`StartLimitBurst=5`.
- **Logs**: the journal is authoritative under systemd; `~/.metewright/serve.log`
  only exists if you ran `metewright serve` with output redirected yourself.
- **Changing the bind**: edit the rendered unit
  (`systemctl --user edit --full metewright-serve.service` or re-render via the
  script's `HOST`/`PORT` overrides), then `daemon-reload` + `restart`.

## Validate the install

```sh
scripts/validate_serve_service.sh                 # checks http://127.0.0.1:8780
scripts/validate_serve_service.sh http://host:port
```

The script prints PASS/FAIL per case and exits non-zero on any failure:

- **positive**: `GET /v1/status` answers 200 JSON; `GET /dashboard` answers 200;
  the unit is `enabled` + `active` when installed via the script.
- **negative**: an unknown route is rejected (4xx, not silently 200); an
  unbound port does not answer (guards the check against a vacuous pass).
