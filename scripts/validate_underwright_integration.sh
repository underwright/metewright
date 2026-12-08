#!/usr/bin/env bash
# gh: prove metewright quota telemetry integrates with underwright end-to-end:
#   collect → ship → POST /v1/observations → seat_states → dispatch quota gate.
# Requires: metewright venv CLI, built underwright dist (UNDERWRIGHT_CLI or
# ~/code/underwright*/dist/cli.js), curl, python3. Prints PASS/FAIL per case,
# exits non-zero on any failure. Cleans up its temp plane and files.
set -u
FAIL=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1 — $2"; FAIL=$((FAIL+1)); }

MW="${MW_BIN:-$HOME/code/metewright/.venv/bin/metewright}"
UW_CLI="${UNDERWRIGHT_CLI:-}"
if [ -z "$UW_CLI" ]; then
  for c in "$HOME/code/underwright-gh487/dist/cli.js" "$HOME/code/underwright/dist/cli.js"; do
    [ -f "$c" ] && UW_CLI="$c" && break
  done
fi
[ -n "$UW_CLI" ] || { echo "no underwright dist/cli.js — set UNDERWRIGHT_CLI"; exit 1; }
command -v "$MW" >/dev/null || { echo "no metewright CLI at $MW — set MW_BIN"; exit 1; }

DIR=$(mktemp -d /tmp/mw-uw-int-XXXX)
PORT=18766
UW_PID=""
cleanup() { [ -n "$UW_PID" ] && kill "$UW_PID" 2>/dev/null; rm -rf "$DIR"; }
trap cleanup EXIT

# --- plane: underwright serve with metewright capacity enabled ----------------
cat > "$DIR/policy.json" <<'JSON'
{"schema_version":1,
 "dispatch":{"enabled":true,"default_workspace":"underwright",
             "workspaces":{"underwright/underwright":"underwright"},
             "harness_order":["claude","codex"]},
 "capacity":{"metewright":{"enabled":true,"stale_after_minutes":30}}}
JSON
UNDERWRIGHT_DB="$DIR/uw.db" UNDERWRIGHT_POLICY="$DIR/policy.json" \
  UNDERWRIGHT_TOKEN="int-test-token" \
  node "$UW_CLI" serve --http "127.0.0.1:$PORT" >"$DIR/serve.log" 2>&1 &
UW_PID=$!
ready() { curl -sf -o /dev/null "http://127.0.0.1:$PORT/health" 2>/dev/null; }
for i in $(seq 1 40); do ready && break; sleep 0.25; done
ready && pass "underwright plane up on :$PORT" || fail "plane start" "$(tail -3 "$DIR/serve.log")"

MW_DB="$DIR/mw.db"
post_obs() { # key state observed_at
  curl -s -o "$DIR/resp.json" -w "%{http_code}" --max-time 10 \
    -H "Authorization: Bearer int-test-token" -H "Content-Type: application/json" \
    -d "{\"schema_version\":\"metewright.observation-batch.v1\",\"observations\":[{\"idempotency_key\":\"$1\",\"observed_at\":\"$3\",\"identity\":{\"provider\":\"claude\",\"account\":\"default\",\"seat\":\"primary\",\"observer\":{\"node\":\"mw-host\",\"harness\":\"claude-code\"}},\"signal\":{\"type\":\"seat_state\",\"facts\":{\"state\":\"$2\"}}}]}" \
    "http://127.0.0.1:$PORT/v1/observations"
}
UW_STORE_JS="${UW_CLI%/cli.js}/store.js"
gate_has_claude() {
  UW_DB="$DIR/uw.db" UNDERWRIGHT_POLICY="$DIR/policy.json" UW_STORE="$UW_STORE_JS" node --input-type=module -e '
const { SqliteStore } = await import(process.env.UW_STORE);
const s = new SqliteStore(process.env.UW_DB);
const m = await s.observedExhaustedProviders();
console.log(m.has("claude") ? "gated" : "open");' 2>/dev/null | tail -1
}

# --- leg 1: real collect on this host, then ship to the plane ----------------
"$MW" collect --db "$MW_DB" --probe claude-code-usage-probe --iterations 1 >"$DIR/collect.json" 2>/dev/null
prov=$(python3 -c "import json;print(json.load(open('$DIR/collect.json'))['provider'])" 2>/dev/null)
[ "$prov" = "claude" ] && pass "collect: claude identity resolved (not unknown)" || fail "collect identity" "provider=$prov"

cat > "$DIR/mw-config.json" <<JSON
{"schema_version":"metewright.config.v1","seats":[],
 "ship":{"endpoint":"http://127.0.0.1:$PORT/v1/observations","batch_size":50}}
JSON
ship_out=$(MW_SHIP_TOKEN="int-test-token" "$MW" ship --db "$MW_DB" --config "$DIR/mw-config.json" 2>&1)
echo "$ship_out" | grep -q '"batches_shipped": [1-9]\|"posted": [1-9]\|shipped' \
  && pass "ship: journal pushed to underwright" || fail "ship" "$(echo "$ship_out" | tail -3)"

sleep 0.3
row=$(python3 -c "import sqlite3;c=sqlite3.connect('$DIR/uw.db');print(c.execute(\"SELECT provider,signal_type FROM observation_journal WHERE provider='claude' ORDER BY received_at DESC LIMIT 1\").fetchone() or '')")
echo "$row" | grep -q "claude" && pass "shipped observations journaled under claude ($row)" || fail "journal" "no claude row"
win=$(python3 -c "import sqlite3;c=sqlite3.connect('$DIR/uw.db');print(c.execute(\"SELECT COUNT(*) FROM seat_quota_windows WHERE provider='claude'\").fetchone()[0])")
[ "$win" != "0" ] && pass "quota_usage folded into seat_quota_windows ($win rows)" || fail "quota windows" "0 claude rows"
python3 -c "import sqlite3;c=sqlite3.connect('$DIR/uw.db');
for w,p,r in c.execute(\"SELECT window_key,percent_used,reset_at FROM seat_quota_windows WHERE provider='claude' ORDER BY window_key\"):
    print(f'  quota window={w} used={p}% resets_at={r}')"

[ "$(gate_has_claude)" = "open" ] && pass "gate open with fresh live quota evidence" || fail "gate after ship" "$(gate_has_claude)"

# --- leg 2: dead seat gates, recovery un-gates -------------------------------
NOW=$(python3 -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat())")
code=$(post_obs "int-expired-1" "expired" "$NOW")
[ "$code" = 200 ] && [ "$(gate_has_claude)" = "gated" ] && pass "fresh expired seat removes claude from eligibility" \
  || fail "expired gating" "post=$code gate=$(gate_has_claude)"

NOW2=$(python3 -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat())")
code=$(post_obs "int-avail-1" "available" "$NOW2")
[ "$code" = 200 ] && [ "$(gate_has_claude)" = "open" ] && pass "fresher available restores eligibility" \
  || fail "recovery" "post=$code gate=$(gate_has_claude)"

# --- negatives ---------------------------------------------------------------
code=$(post_obs "int-stale-1" "exhausted" "2000-01-01T00:00:00Z")
sleep 0.2
[ "$(gate_has_claude)" = "open" ] && pass "stale dead seat never gates (degraded mode)" || fail "stale seat" "gate=$(gate_has_claude)"

code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 -X POST -H "Content-Type: application/json" \
  -d '{"schema_version":"metewright.observation-batch.v1","observations":[]}' "http://127.0.0.1:$PORT/v1/observations")
[ "$code" = 401 ] && pass "unauthenticated ship rejected (401)" || fail "auth" "got $code"

code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 -X POST -H "Authorization: Bearer int-test-token" \
  -H "Content-Type: application/json" -d '{"schema_version":"wrong","observations":[]}' "http://127.0.0.1:$PORT/v1/observations")
[ "$code" = 422 ] && pass "malformed envelope rejected (422)" || fail "envelope" "got $code"

echo
[ "$FAIL" -eq 0 ] && echo "ALL INTEGRATION CHECKS PASSED" || { echo "$FAIL check(s) FAILED"; exit 1; }
