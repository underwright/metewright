# Standalone web dashboard

`GET /` or `GET /dashboard` serves the small operational fleet panel built into the Metewright service. It uses one self-contained HTML document with inline CSS and JavaScript: no JavaScript framework, build step, CDN, or additional runtime dependency.

## What it shows

Each provider/account/seat row shows:

- availability state (`available`, `constrained`, `exhausted`, `expired`, `disabled`, or `unknown`);
- freshness/staleness, with stale rows visually de-emphasized;
- countdown to quota reset plus the factual reset timestamp when known, alongside separate
  use-it-or-lose-it credit expiry countdowns labeled `credit <pool> expires` (expiry is capacity
  evaporation, not reset/recovery);
- latest observation time and provenance badge;
- deterministic burn rate and predicted exhaustion, explicitly labeled as inference;
- manual attestation controls for `available`, `exhausted`, and `disabled`, with an optional reset time.

The seat detail page shows the seat's declared `plan.billing` summary (amount/currency/period and next renewal) alongside source/registration facts, and both seat editors accept `plan.billing` JSON directly.

State is rendered as a pill plus a leading color indicator on the row's first cell — rows keep
readable text rather than whole-row background fills.

## Views

### Fleet

The default fleet table described above. The header strip also reports the
declared cost rollup from `GET /v1/status` → `fleet.cost`: monthly-equivalent
spend per currency (`cost/mo (declared)`, with the count of priced seats) and
the soonest `plan.billing.renews_at` event (`next bill`).

### Timeline

Reconstructs a fleet snapshot at every observation instant over the last `24h`, `72h`, or `7d` (via
`GET /v1/snapshots`), scrubbed with a time slider. Shows a loading indicator and disables the slider
while the snapshot set is fetched; a **State** filter narrows the seats shown in each snapshot and the
summary reports `filtered: X/Y` seats.

### Manage seats

Registers seat identities (`PUT /v1/seats` with provider/account/seat plus optional capabilities and plan
JSON) so they appear in status and pick even before observations exist, and soft-disables seats
(`DELETE /v1/seats/{provider}/{seat}`). Disabled seats remain visible in the fleet/manage inventory as
`disabled` rather than vanishing; they are excluded only from active-capacity pick/forecast surfaces.

### Seat detail

Per-seat view: usage-series charts for each quota window with reset markers, the derived facts panel,
editable capabilities/plan, the full observation history — each reading summarized (state, used/limit,
reset, reason) with an expandable raw-JSON detail — and operator annotations
(`POST /v1/observations/annotate`). The management button toggles with registry state: disabling pauses
collection/allocation while keeping the seat visible, and re-enable issues `PUT /v1/seats` with
`disabled: false` so a bound seat resumes on a later collector cycle.

## Fleet filtering and trend controls

A filter toolbar above the fleet table narrows rows without reloading:

- **Show** — `available`, `limited / constrained`, `exhausted`, `expired`, `unknown`, `disabled`,
  `stale evidence`, or `may run out soon` (predicted exhaustion inside the configured threshold);
- **Runs out <** — a duration such as `30m`, `2h`, `1d` restricting rows (and the exhaustion-risk ribbon)
  to seats whose inferred `projected_exhausted_at` falls within it;
- **Trend window** — the lookback window passed to `/v1/forecast?window=` for the burn-rate trend
  (default `6h`). Shorter windows react faster to recent usage but require denser evidence; a window too
  narrow to hold enough observations simply yields no projection rather than a fabricated one.

Durations use `s`/`m`/`h`/`d` suffixes. Values persist for the browser session and the applied trend window
is echoed per row (`inference (…, trend over 1h)`).

The first page load is server-rendered when the service has no authentication configured, so fixture fleets are visible without JavaScript execution. The browser then refreshes `/v1/status` and `/v1/forecast?horizon=24h` every 30 seconds and re-renders rows using DOM text nodes rather than HTML injection.

## Managing seats, probes, and config

The **Manage seats** view registers seat identities (`PUT /v1/seats`) and soft-disables them
(`DELETE /v1/seats/{provider}/{seat}`). Seat-write responses surface the API's collection-readiness
note when a seat is disabled or has no probe bindings, so registration cannot look like active
collection when nothing will be probed. A **Probe bindings** panel edits each seat's `probes[]`
array through `PUT /v1/config`: probe names validate client-side against `GET /v1/probes` and the whole
document validates server-side against `metewright.config.v1` (unknown probes, non-allowlisted options,
and secret-like keys are refused and the file is left untouched). Seats listed union registry +
`config.json` entries, so a registry-only seat can gain its first binding here.

Writes persist atomically to the config file (previous file kept as `.bak`, temp+rename) and apply to
the running server's in-memory config immediately for `seats`/`probes`/`capability_matrix`/`alerts`/
`service.auth`; the collector re-reads the file and uses the new bindings on its next cycle. The
response and UI flag `restart_required_for` sections (`store`, `ship`, `retention`,
bind/security `service.*`). A collapsed *raw config* editor exposes the full document for those
restart-gated sections. Config writes require write authorization when tokens are configured.

## Authentication and data minimization

When bearer authentication is configured, the dashboard shell is public but contains no fleet data. The operator pastes a read or write token into the page; it is kept only in browser `sessionStorage` and sent as the `Authorization` header to same-origin API requests. `/v1/*` endpoints remain bearer-protected. Manual attestation is a write and therefore requires write authorization.

The Content-Security-Policy is restrictive: no external scripts, styles, frames, or connect targets. JavaScript may connect only to the same origin.

## Manual attestation semantics

Controls create schema-valid `seat_state` observations with `manual` provenance and a one-hour staleness window. They are evidence, not permanent overrides. Newer or stronger evidence can supersede them under the normal deterministic derivation rules. A manual `disabled` attestation means the operator has intentionally removed the seat from allocation consideration until fresher evidence supersedes that attestation or the attestation expires; marking it `available` is the evidence-level re-enable path. Registry-disabled seats are different lifecycle state: their rows hide these attestation controls and must be re-enabled from seat detail, because fresh observations alone do not clear the registry flag.

Validate rendering, fixture state coverage, stale/unknown handling, inference labeling, manual attestation round-trips, malformed-input rejection, CSP/dependency constraints, and authenticated-shell behavior with:

```bash
python scripts/validate_dashboard.py
python scripts/validate_credit_expiry.py   # credit expiry facts/inference surfaced distinctly (gh-154)
```
