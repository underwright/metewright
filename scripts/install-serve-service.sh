#!/usr/bin/env bash
# install-serve-service.sh — install the metewright web service (/v1 API +
# dashboard, `metewright serve`) as a systemd USER unit.
#
# Usage:
#   scripts/install-serve-service.sh            # render + install + enable --now
#   scripts/install-serve-service.sh --uninstall
#   scripts/install-serve-service.sh --print    # render to stdout, do not install
#
# Environment overrides:
#   METEWRIGHT         metewright binary (default: $PATH lookup)
#   MW_CONFIG          config path (default: ~/.metewright/config.json)
#   MW_DB              journal DB (default: ~/.metewright/metewright.db)
#   HOST               bind host (default: 127.0.0.1)
#   PORT               bind port (default: 8780)
set -euo pipefail

UNIT_NAME=metewright-serve.service
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
TEMPLATE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/packaging/${UNIT_NAME}"

METEWRIGHT=${METEWRIGHT:-$(command -v metewright || true)}
MW_CONFIG=${MW_CONFIG:-$HOME/.metewright/config.json}
MW_DB=${MW_DB:-$HOME/.metewright/metewright.db}
HOST=${HOST:-127.0.0.1}
PORT=${PORT:-8780}

render() {
  sed -e "s|@METEWRIGHT@|${METEWRIGHT}|g" \
      -e "s|@MW_CONFIG@|${MW_CONFIG}|g" \
      -e "s|@MW_DB@|${MW_DB}|g" \
      -e "s|@HOST@|${HOST}|g" \
      -e "s|@PORT@|${PORT}|g" "$TEMPLATE"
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
  echo "warning: $MW_CONFIG does not exist; serving an empty config" >&2
  echo "         (run 'metewright init' or copy examples/config/ai-subscriptions.json to seed one)" >&2
fi
if ! systemctl --user list-units >/dev/null 2>&1; then
  echo "error: no systemd --user manager on this session (log in via PAM or use cron/ExecStart manually)" >&2
  exit 2
fi

mkdir -p "$UNIT_DIR" "$(dirname "$MW_DB")"
render > "$UNIT_DIR/$UNIT_NAME"
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT_NAME"
echo "installed and started $UNIT_NAME"
echo "  status:  systemctl --user status $UNIT_NAME"
echo "  logs:    journalctl --user -u $UNIT_NAME -f"
echo "  url:     http://${HOST}:${PORT}/"
echo "  stop:    systemctl --user stop $UNIT_NAME"

if [[ $(loginctl show-user "$USER" -p Linger 2>/dev/null | cut -d= -f2) != yes ]]; then
  echo "" >&2
  echo "warning: lingering is off for $USER — the unit starts on login, not at boot." >&2
  echo "         run 'sudo loginctl enable-linger $USER' to start it when the host boots." >&2
fi
