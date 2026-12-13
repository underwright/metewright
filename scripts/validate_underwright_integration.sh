#!/usr/bin/env bash
# gh: prove metewright quota telemetry integrates with underwright end-to-end:
#   collect → ship → POST /v1/observations → seat_states → dispatch quota gate.
# gh-101 adds HA ship + dedup cases:
#   positive: ship succeeds via the 2nd endpoint while the 1st is fully offline
#   negative: with only a dead endpoint the batch stays queued (cursor does not
#             advance, nothing dropped) and drains once a live sink is given
#   dedup:    re-shipping the same journal to a new sink URL alias is deduped by
#             idempotency key (no new journal rows); a single-seat provider is
#             never "ambiguous" in `metewright availability`, while a genuinely
#             multi-account seat still is.
# Requires: metewright venv CLI, curl, python3, node, and a plane that serves
# /v1/observations. Since gh-574 the ship route lives in underwright-pro, so the
# plane is launched from UW_PRO_DIR (default ~/code/repos/underwright-pro, needs
# `npm ci && npm run build`). Set UNDERWRIGHT_CLI to use a pre-gh-574 OSS dist
# instead. Prints PASS/FAIL per case, exits non-zero on any failure. Cleans up
# its temp plane and files.
set -u
FAIL=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1 — $2"; FAIL=$((FAIL+1)); }

MW="${MW_BIN:-$HOME/code/metewright/.venv/bin/metewright}"
MW_REPO="$(cd "$(dirname "$0")/.." && pwd)"
CLAUDE_FIXTURE="$MW_REPO/examples/probes/claude/recorded-usage-response.json"
UW_PRO_DIR="${UW_PRO_DIR:-$HOME/code/repos/underwright-pro}"
UW_CLI="${UNDERWRIGHT_CLI:-}"
UW_MODE=""
if [ -n "$UW_CLI" ]; then
  UW_MODE=oss; UW_DIST="$(dirname "$UW_CLI")"
elif [ -f "$UW_PRO_DIR/dist/metewright/index.js" ] && [ -f "$UW_PRO_DIR/node_modules/underwright/dist/server.js" ]; then
  UW_MODE=pro; UW_DIST="$UW_PRO_DIR/node_modules/underwright/dist"
fi
[ -n "$UW_MODE" ] || { echo "FAIL setup — no plane: build underwright-pro at UW_PRO_DIR=$UW_PRO_DIR or set UNDERWRIGHT_CLI"; exit 1; }
command -v "$MW" >/dev/null || { echo "FAIL setup — no metewright CLI at $MW — set MW_BIN"; exit 1; }
[ -f "$CLAUDE_FIXTURE" ] || { echo "FAIL setup — missing fixture $CLAUDE_FIXTURE"; exit 1; }

DIR=$(mktemp -d /tmp/mw-uw-int-XXXX)
PORT=${PORT:-18766}
DEAD_PORT=${DEAD_PORT:-18799}   # nothing listens here: a fully offline member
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
if [ "$UW_MODE" = pro ]; then
  # gh-574: OSS core + licensed pro plane, wired the way a pro deploy does.
  cat > "$DIR/plane.mjs" <<'JS'
const pro = process.env.UW_PRO_DIR;
const { serveHttp } = await import(`${pro}/node_modules/underwright/dist/server.js`);
const { issueLicense, verifyLicense } = await import(`${pro}/dist/license.js`);
const { registerMetewrightPlane } = await import(`${pro}/dist/metewright/index.js`);
const secret = "int-test-license";
const license = verifyLicense(issueLicense({ org: "int-test", expires: "2999-01-01", features: ["metewright-capacity"] }, secret), secret);
const plane = registerMetewrightPlane(license, { poll: false });
await serveHttp(process.env.UNDERWRIGHT_DB, "127.0.0.1", Number(process.env.PORT), process.env.UNDERWRIGHT_TOKEN, { extraRoutes: plane.extraRoutes });
JS
  UNDERWRIGHT_DB="$DIR/uw.db" UNDERWRIGHT_POLICY="$DIR/policy.json" UNDERWRIGHT_TOKEN="int-test-token" \
    UW_PRO_DIR="$UW_PRO_DIR" PORT="$PORT" node "$DIR/plane.mjs" >"$DIR/serve.log" 2>&1 &
else
  UNDERWRIGHT_DB="$DIR/uw.db" UNDERWRIGHT_POLICY="$DIR/policy.json" \
    UNDERWRIGHT_TOKEN="int-test-token" \
    node "$UW_CLI" serve --http "127.0.0.1:$PORT" >"$DIR/serve.log" 2>&1 &
fi
UW_PID=$!
ready() { curl -sf -o /dev/null "http://127.0.0.1:$PORT/health" 2>/dev/null; }
for i in $(seq 1 40); do ready && break; sleep 0.25; done
ready && pass "underwright plane ($UW_MODE) up on :$PORT" || fail "plane start" "$(tail -3 "$DIR/serve.log")"

MW_DB="$DIR/mw.db"
post_obs() { # key state observed_at [account seat node]
  curl -s -o "$DIR/resp.json" -w "%{http_code}" --max-time 10 \
    -H "Authorization: Bearer int-test-token" -H "Content-Type: application/json" \
    -d "{\"schema_version\":\"metewright.observation-batch.v1\",\"observations\":[{\"idempotency_key\":\"$1\",\"observed_at\":\"$3\",\"identity\":{\"provider\":\"claude\",\"account\":\"${4:-default}\",\"seat\":\"${5:-primary}\",\"observer\":{\"node\":\"${6:-mw-host}\",\"harness\":\"claude-code\"}},\"signal\":{\"type\":\"seat_state\",\"facts\":{\"state\":\"$2\"}}}]}" \
    "http://127.0.0.1:$PORT/v1/observations"
}
UW_STORE_JS="$UW_DIST/store.js"
gate_has_claude() {
  # pro mode: the gate resolves the metewright CapacityProvider through the OSS
  # registry, so this process registers the licensed plane first (gh-574).
  UW_DB="$DIR/uw.db" UNDERWRIGHT_POLICY="$DIR/policy.json" UW_STORE="$UW_STORE_JS" \
  UW_MODE="$UW_MODE" UW_PRO_DIR="$UW_PRO_DIR" node --input-type=module -e '
if (process.env.UW_MODE === "pro") {
  const pro = process.env.UW_PRO_DIR;
  const { issueLicense, verifyLicense } = await import(`${pro}/dist/license.js`);
  const { registerMetewrightPlane } = await import(`${pro}/dist/metewright/index.js`);
  const secret = "int-test-license";
  registerMetewrightPlane(verifyLicense(issueLicense({ org: "int-test", expires: "2999-01-01", features: ["metewright-capacity"] }, secret), secret), { poll: false });
}
const { SqliteStore } = await import(process.env.UW_STORE);
const s = new SqliteStore(process.env.UW_DB);
const m = await s.observedExhaustedProviders();
console.log(m.has("claude") ? "gated" : "open");' 2>"$DIR/gate.err" | tail -1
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
# The gate closes only when EVERY fresh seat of a provider is dead (gh-574
# seatGate), so expire each claude seat the plane knows about (leg 1's real
# collect seat + the synthetic one), then check the provider is gated.
NOW=$(python3 -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat())")
code=$(post_obs "int-expired-1" "expired" "$NOW")
i=0
while IFS='|' read -r acct seat node; do
  i=$((i+1)); [ -n "$seat" ] || continue
  c=$(post_obs "int-expired-seat-$i" "expired" "$NOW" "${acct:-default}" "$seat" "$node"); [ "$c" = 200 ] || code=$c
done < <(python3 -c "import sqlite3;c=sqlite3.connect('$DIR/uw.db')
for a,s,n in c.execute(\"SELECT account_key,seat,node FROM seat_states WHERE provider='claude'\"): print(f'{a}|{s}|{n}')")
[ "$code" = 200 ] && [ "$(gate_has_claude)" = "gated" ] && pass "fresh expired seats remove claude from eligibility" \
  || fail "expired gating" "post=$code gate=$(gate_has_claude) $(tail -1 "$DIR/gate.err" 2>/dev/null)"

NOW2=$(python3 -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat())")
code=$(post_obs "int-avail-1" "available" "$NOW2")
[ "$code" = 200 ] && [ "$(gate_has_claude)" = "open" ] && pass "fresher available restores eligibility" \
  || fail "recovery" "post=$code gate=$(gate_has_claude)"

# --- gh-101: HA multi-endpoint ship, queued-not-dropped, dedup ---------------
LIVE="http://127.0.0.1:$PORT/v1/observations"
DEAD="http://127.0.0.1:$DEAD_PORT/v1/observations"
journal_count() { python3 -c "import sqlite3;c=sqlite3.connect('$DIR/uw.db');print(c.execute('SELECT COUNT(*) FROM observation_journal').fetchone()[0])"; }
mw_count() { python3 -c "import sqlite3;c=sqlite3.connect('$1');print(c.execute('SELECT COUNT(*) FROM metewright_observations').fetchone()[0])"; }
mw_max_seq() { python3 -c "import sqlite3;c=sqlite3.connect('$1');print(c.execute('SELECT COALESCE(MAX(sequence),0) FROM metewright_observations').fetchone()[0])"; }
cursor_of() { python3 -c "import sqlite3;c=sqlite3.connect('$1');r=c.execute('SELECT last_sequence FROM metewright_ship_state WHERE sink=?',('$2',)).fetchone();print(r[0] if r else 0)"; }
jget() { python3 -c "import json,sys
try: d=json.loads(sys.stdin.read())
except Exception: print(''); sys.exit()
v=d
for k in '$1'.split('.'):
    v=v.get(k) if isinstance(v,dict) else (v[int(k)] if isinstance(v,list) and k.isdigit() and int(k)<len(v) else None)
print('' if v is None else v)"; }
# Deterministic journal: recorded claude response, single configured seat.
fixture_collect() { # db config
  "$MW" collect --db "$1" --config "$2" --probe claude-code-usage-probe \
    --claude-recorded-response "$CLAUDE_FIXTURE" >"$DIR/fx-collect.json" 2>/dev/null
}
cat > "$DIR/single-seat.json" <<JSON
{"schema_version":"metewright.config.v1",
 "seats":[{"provider":"claude","account":"acme","seat":"primary","probes":[{"name":"claude-code-usage-probe"}]}]}
JSON
curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$DEAD_PORT/" && fail "dead endpoint setup" "port $DEAD_PORT is answering" \
  || pass "endpoint $DEAD_PORT is fully offline (connection refused)"

# positive: first configured member offline → delivered via the second.
HA_DB="$DIR/mw-ha.db"
fixture_collect "$HA_DB" "$DIR/single-seat.json"
ha_n=$(mw_count "$HA_DB"); ha_seq=$(mw_max_seq "$HA_DB"); before=$(journal_count)
t0=$(date +%s)
ha_out=$(MW_SHIP_TOKEN="int-test-token" "$MW" ship --db "$HA_DB" --config "$DIR/single-seat.json" \
  --endpoint "$DEAD" --endpoint "$LIVE" --timeout 5 2>/dev/null); ha_rc=$?
elapsed=$(( $(date +%s) - t0 )); after=$(journal_count)
ha_status=$(echo "$ha_out" | jget status); ha_ep=$(echo "$ha_out" | jget endpoint)
ha_failed=$(echo "$ha_out" | jget failed_members.0.endpoint); ha_shipped=$(echo "$ha_out" | jget shipped)
if [ "$ha_rc" = 0 ] && [ "$ha_status" = ok ] && [ "$ha_ep" = "$LIVE" ] && [ "$ha_failed" = "$DEAD" ] \
   && [ "$ha_shipped" = "$ha_n" ] && [ $((after - before)) = "$ha_n" ] && [ "$elapsed" -lt 300 ]; then
  pass "ship survives dead first endpoint: $ha_n obs via 2nd member in ${elapsed}s (< one */5 cycle)"
else
  fail "multi-endpoint failover" "rc=$ha_rc status=$ha_status endpoint=$ha_ep failed=$ha_failed shipped=$ha_shipped/$ha_n journal+=$((after - before)) ${elapsed}s"
fi
[ "$(cursor_of "$HA_DB" "$LIVE")" = "$ha_seq" ] && [ "$(cursor_of "$HA_DB" "$DEAD")" = 0 ] \
  && pass "cursor advanced only for the member that accepted" \
  || fail "failover cursors" "live=$(cursor_of "$HA_DB" "$LIVE") dead=$(cursor_of "$HA_DB" "$DEAD") want $ha_seq/0"

# negative: only endpoint dead → batch stays queued, cursor unchanged, not dropped.
Q_DB="$DIR/mw-queued.db"
fixture_collect "$Q_DB" "$DIR/single-seat.json"
q_n=$(mw_count "$Q_DB"); q_seq=$(mw_max_seq "$Q_DB"); before=$(journal_count)
q_out=$(MW_SHIP_TOKEN="int-test-token" "$MW" ship --db "$Q_DB" --config "$DIR/single-seat.json" \
  --endpoint "$DEAD" --timeout 5 2>/dev/null); q_rc=$?
q_status=$(echo "$q_out" | jget status)
if [ "$q_rc" != 0 ] && [ "$q_status" = error ] && [ "$(cursor_of "$Q_DB" "$DEAD")" = 0 ] \
   && [ "$(mw_count "$Q_DB")" = "$q_n" ] && [ "$(journal_count)" = "$before" ]; then
  pass "single dead endpoint: ship fails (rc=$q_rc), cursor stays 0, $q_n obs still queued"
else
  fail "dead-only endpoint" "rc=$q_rc status=$q_status cursor=$(cursor_of "$Q_DB" "$DEAD") local=$(mw_count "$Q_DB")/$q_n journal=$(journal_count)/$before"
fi
# ...and the queued batch drains intact once a live sink is reachable.
d_out=$(MW_SHIP_TOKEN="int-test-token" "$MW" ship --db "$Q_DB" --config "$DIR/single-seat.json" \
  --endpoint "$LIVE" --timeout 5 2>/dev/null)
[ "$(echo "$d_out" | jget shipped)" = "$q_n" ] && [ "$(cursor_of "$Q_DB" "$LIVE")" = "$q_seq" ] \
  && pass "queued batch drained intact on recovery ($q_n obs)" \
  || fail "queued drain" "shipped=$(echo "$d_out" | jget shipped)/$q_n cursor=$(cursor_of "$Q_DB" "$LIVE")"

# dedup (sink): re-ship the same journal under a new sink URL alias (fresh
# cursor) — idempotency keys dedupe at the plane, no new journal rows.
ALIAS="http://localhost:$PORT/v1/observations"
before=$(journal_count)
r_out=$(MW_SHIP_TOKEN="int-test-token" "$MW" ship --db "$HA_DB" --config "$DIR/single-seat.json" \
  --endpoint "$ALIAS" --timeout 5 2>/dev/null)
[ "$(echo "$r_out" | jget status)" = ok ] && [ "$(journal_count)" = "$before" ] \
  && pass "re-shipped batch deduped by idempotency key (journal stays $before)" \
  || fail "reship dedup" "status=$(echo "$r_out" | jget status) journal=$(journal_count) want $before"

# dedup (seat identity): ad-hoc collect resolves the single configured seat's
# account, so availability is never ambiguous for a single-seat provider.
av_out=$("$MW" availability --db "$HA_DB" --config "$DIR/single-seat.json" --provider claude --seat primary 2>&1); av_rc=$?
acct=$(python3 -c "import sqlite3,json;c=sqlite3.connect('$HA_DB');print(sorted({json.loads(r[0])['identity'].get('account') or '' for r in c.execute('SELECT payload FROM metewright_observations')}))")
if [ "$av_rc" = 0 ] && ! echo "$av_out" | grep -qi ambiguous && [ "$acct" = "['acme']" ]; then
  pass "single-seat provider not ambiguous; journaled accounts=$acct"
else
  fail "single-seat availability" "rc=$av_rc accounts=$acct $(echo "$av_out" | tail -1)"
fi
# negative: a genuinely multi-account seat must still demand --account.
cat > "$DIR/multi-seat.json" <<JSON
{"schema_version":"metewright.config.v1",
 "seats":[{"provider":"claude","account":"acme","seat":"primary","probes":[{"name":"claude-code-usage-probe"}]},
          {"provider":"claude","account":"globex","seat":"primary","probes":[{"name":"claude-code-usage-probe"}]}]}
JSON
mv_out=$("$MW" availability --db "$HA_DB" --config "$DIR/multi-seat.json" --provider claude --seat primary 2>&1); mv_rc=$?
[ "$mv_rc" != 0 ] && echo "$mv_out" | grep -qi ambiguous \
  && pass "multi-account seat still reported ambiguous without --account" \
  || fail "multi-account guard" "rc=$mv_rc $(echo "$mv_out" | tail -1)"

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
