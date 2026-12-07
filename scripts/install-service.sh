#!/usr/bin/env bash
# install-service.sh — install the metewright collector as a systemd USER unit.
#
# Usage:
#   scripts/install-service.sh            # render + install + enable --now
#   scripts/install-service.sh --uninstall
#   scripts/install-service.sh --print    # render to stdout, do not install
#
# Environment overrides:
#   METEWRIGHT         metewright binary (default: $PATH lookup)
#   MW_CONFIG          config path (default: ~/.metewright/config.json)
#   MW_DB              journal DB (default: ~/.metewright/metewright.db)
#   INTERVAL_SECONDS   collect cycle interval (default: 300)
#   HEALTH_FILE        liveness file (default: ~/.metewright/monitor-health.json)
set -euo pipefail

UNIT_NAME=metewright-collector.service
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
TEMPLATE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/packaging/${UNIT_NAME}"

METEWRIGHT=${METEWRIGHT:-$(command -v metewright || true)}
MW_CONFIG=${MW_CONFIG:-$HOME/.metewright/config.json}
MW_DB=${MW_DB:-$HOME/.metewright/metewright.db}
INTERVAL=${INTERVAL_SECONDS:-300}
HEALTH_FILE=${HEALTH_FILE:-$HOME/.metewright/monitor-health.json}

render() {
  sed -e "s|@METEWRIGHT@|${METEWRIGHT}|g" \
      -e "s|@MW_CONFIG@|${MW_CONFIG}|g" \
      -e "s|@MW_DB@|${MW_DB}|g" \
      -e "s|@INTERVAL@|${INTERVAL}|g" \
      -e "s|@HEALTH_FILE@|${HEALTH_FILE}|g" "$TEMPLATE"
}

if [[ ${1:-} == --uninstall ]]; then
  systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT_NAME"
  systemctl --user daemon-reload
  echo "uninstalled $UNIT_NAME"
  exit 0
fi

if [[ ${1:-} == --print ]]; then
  render
  exit 0
fi

if [[ -z $METEWRIGHT ]]; then
  echo "error: metewright not on PATH; set METEWRIGHT=/path/to/metewright" >&2
  exit 2
fi
if [[ ! -f $MW_CONFIG ]]; then
  echo "error: $MW_CONFIG does not exist (init or copy a config first)" >&2
  exit 2
fi
if ! systemctl --user list-units >/dev/null 2>&1; then
  echo "error: no systemd --user manager on this session (log in via PAM or use cron/ExecStart manually)" >&2
  exit 2
fi

mkdir -p "$UNIT_DIR" "$(dirname "$MW_DB")" "$(dirname "$HEALTH_FILE")"
render > "$UNIT_DIR/$UNIT_NAME"
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT_NAME"
echo "installed and started $UNIT_NAME"
echo "  status:  systemctl --user status $UNIT_NAME"
echo "  logs:    journalctl --user -u $UNIT_NAME -f"
echo "  health:  cat $HEALTH_FILE"
echo "  stop:    systemctl --user stop $UNIT_NAME"
