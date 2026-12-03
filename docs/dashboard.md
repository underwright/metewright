# Standalone web dashboard

`GET /` or `GET /dashboard` serves the small operational fleet panel built into the Metewright service. It uses one self-contained HTML document with inline CSS and JavaScript: no JavaScript framework, build step, CDN, or additional runtime dependency.

## What it shows

Each provider/account/seat row shows:

- availability state (`available`, `constrained`, `exhausted`, `expired`, `disabled`, or `unknown`);
- freshness/staleness, with stale rows visually de-emphasized;
- countdown to reset plus the factual reset timestamp when known;
- latest observation time and provenance badge;
- deterministic burn rate and predicted exhaustion, explicitly labeled as inference;
- manual attestation controls for `available`, `exhausted`, and `disabled`, with an optional reset time.

The first page load is server-rendered when the service has no authentication configured, so fixture fleets are visible without JavaScript execution. The browser then refreshes `/v1/status` and `/v1/forecast?horizon=24h` every 30 seconds and re-renders rows using DOM text nodes rather than HTML injection.

## Authentication and data minimization

When bearer authentication is configured, the dashboard shell is public but contains no fleet data. The operator pastes a read or write token into the page; it is kept only in browser `sessionStorage` and sent as the `Authorization` header to same-origin API requests. `/v1/*` endpoints remain bearer-protected. Manual attestation is a write and therefore requires write authorization.

The Content-Security-Policy is restrictive: no external scripts, styles, frames, or connect targets. JavaScript may connect only to the same origin.

## Manual attestation semantics

Controls create schema-valid `seat_state` observations with `manual` provenance and a one-hour staleness window. They are evidence, not permanent overrides. Newer or stronger evidence can supersede them under the normal deterministic derivation rules. `disabled` means the operator has intentionally removed the seat from allocation consideration until fresher evidence supersedes that attestation or the attestation expires. Marking a seat `available` is the re-enable path.

Validate rendering, fixture state coverage, stale/unknown handling, inference labeling, manual attestation round-trips, malformed-input rejection, CSP/dependency constraints, and authenticated-shell behavior with:

```bash
python scripts/validate_dashboard.py
```
