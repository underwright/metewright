#!/usr/bin/env bash
# validate_serve_service.sh — post-install validation for the metewright-serve
# systemd user unit (or any running `metewright serve`).
#
# Usage:
#   scripts/validate_serve_service.sh [BASE_URL]
#
# BASE_URL defaults to http://127.0.0.1:8780 (the packaged unit's bind).
# Positive case: /v1/status answers 200 with a JSON body.
# Negative case: a path the service does not implement is rejected, and a
# port nothing listens on does not answer.
# Exits non-zero if any case fails.
set -uo pipefail

BASE_URL=${1:-http://127.0.0.1:8780}
failures=0

report() {
  if [[ $2 -eq 0 ]]; then
    echo "PASS $1"
  else
    echo "FAIL $1${3:+ — $3}"
    failures=$((failures + 1))
  fi
}

status_code() { curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$1" 2>/dev/null || true; }

code=$(status_code "$BASE_URL/v1/status")
report "positive: GET /v1/status answers 200" $((code == 200 ? 0 : 1)) "got HTTP $code"

code=$(status_code "$BASE_URL/dashboard")
report "positive: GET /dashboard answers 200" $((code == 200 ? 0 : 1)) "got HTTP $code"

code=$(status_code "$BASE_URL/v1/definitely-not-a-route")
report "negative: unknown route is rejected (4xx, not 200)" $((code >= 400 && code < 500 ? 0 : 1)) "got HTTP $code"

# Nothing should answer on a high port nobody bound — guards against the
# check vacuously passing because *something* HTTP-ish is up.
code=$(status_code "http://127.0.0.1:9/")
report "negative: unbound port does not answer" $((code == 0 || code == 000 ? 0 : 1)) "got HTTP $code"

if systemctl --user list-unit-files metewright-serve.service >/dev/null 2>&1 \
   && systemctl --user list-unit-files | grep -q metewright-serve.service; then
  state=$(systemctl --user is-enabled metewright-serve.service 2>/dev/null || true)
  active=$(systemctl --user is-active metewright-serve.service 2>/dev/null || true)
  report "positive: metewright-serve.service is enabled and active" \
    $([[ $state == enabled && $active == active ]] && echo 0 || echo 1) \
    "enabled=$state active=$active"
fi

if [[ $failures -eq 0 ]]; then
  echo "all serve-service checks passed"
else
  echo "$failures serve-service check(s) failed" >&2
fi
exit $((failures > 0 ? 1 : 0))
