import functools
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from opentelemetry.trace import Status, StatusCode

from metewright.agents import agents_status_document, validate_required
from metewright.api import (
    allocations_document,
    append_catalog_override_document,
    availability_response,
    calibration_response,
    catalog_candidates_response,
    catalog_diff_response,
    catalog_snapshots_response,
    disable_seat,
    entitlement_detail_response,
    entitlements_response,
    fit_observation,
    forecast_document,
    import_catalog_document,
    parse_horizon,
    pick_document,
    portfolio_events_response,
    portfolio_members_response,
    probes_document,
    register_portfolio_entitlement,
    register_portfolio_member,
    register_seat,
    resolve_identity_key,
    revoke_entitlement_response,
    seat_consumers_document,
    seat_detail_document,
    validate_annotate_request,
    validate_consumption_report,
    validate_fit_report,
    validate_pick_request,
)
from metewright.collection import collect_now
from metewright.config import config_document, save_config
from metewright.dashboard import render_dashboard
from metewright.decisions import record_decision
from metewright.derive import format_time, parse_time, utc_now
from metewright.metrics import compute_metrics, replay_from_journal
from metewright.portfolio import caller_principal
from metewright.preflight import preflight_document, validate_preflight_request
from metewright.security import (
    configured_token,
    read_authorized,
    request_credential,
    sanitize_observation,
    write_authorization,
)
from metewright.series import (
    history_document,
    parse_bucket_seconds,
    parse_range_param,
    seats_document,
    series_document,
    snapshots_document,
)
from metewright.service import quotas_document, seat_config_map, status_document
from metewright.store import IdempotencyConflictError
from metewright.telemetry import init_telemetry
from metewright.validation import validate_observation

MAX_BODY_BYTES = 1024 * 1024

log = logging.getLogger(__name__)


def _traced_request(fn):
    """Per-request telemetry: INFO log line + OTel span + 500 on unhandled error.

    Every request logs `METHOD path -> status in N ms` so crash diagnosis and
    slow-endpoint analysis work from stderr alone; the span carries the same
    attributes for OTLP collectors. An unhandled exception is logged with a
    traceback and answered 500 instead of silently dropping the connection.
    """

    @functools.wraps(fn)
    def wrapper(self):
        method = fn.__name__[3:].upper()
        path = urlsplit(self.path).path
        started = time.monotonic()
        self._mw_status = None
        with init_telemetry().start_as_current_span("http.request") as span:
            span.set_attributes({"http.method": method, "http.path": path})
            try:
                fn(self)
            except (BrokenPipeError, ConnectionResetError):
                log.warning("client disconnected mid-request: %s %s", method, path)
            except Exception as exc:
                span.record_exception(exc)
                log.exception("unhandled error in %s %s", method, path)
                if self._mw_status is None:
                    try:
                        self._send_json(500, {"error": "internal_error"})
                    except Exception:
                        log.warning("could not send 500 response for %s %s", method, path, exc_info=True)
            duration_ms = (time.monotonic() - started) * 1000
            status = self._mw_status or 0
            span.set_attributes({"http.status_code": status, "http.duration_ms": round(duration_ms, 1)})
            if status >= 500:
                span.set_status(Status(StatusCode.ERROR, f"http {status}"))
            log.info("%s %s -> %s in %.1fms", method, path, status or "-", duration_ms)

    return wrapper


def make_handler(store, config, config_path=None):
    class MetewrightHandler(BaseHTTPRequestHandler):
        server_version = "metewright/0.1"

        def _send_json(self, status_code: int, payload: dict, cache_control: str | None = None):
            self._mw_status = status_code
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if cache_control is not None:
                self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status_code: int, body: str):
            self._mw_status = status_code
            payload = body.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

        def _read_json_body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(400, {"error": "invalid_content_length"})
                return None
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return None

        def _credential(self):
            """Bearer credential from the Authorization header, a ?token=/
            ?access_token= query parameter, or the metewright_token cookie."""
            query = parse_qs(urlsplit(self.path).query)
            token = (query.get("token") or query.get("access_token") or [None])[0]
            return request_credential(self.headers.get("Authorization"), token, self.headers.get("Cookie"))

        def _read_allowed(self):
            return read_authorized(config, self._credential())

        def _write_guard(self):
            """Enforce write auth; sends 401/403 and returns False when denied."""
            write_auth = write_authorization(config, self._credential())
            if write_auth == "unauthenticated":
                self._send_json(401, {"error": "unauthorized"})
                return False
            if write_auth == "forbidden":
                self._send_json(403, {"error": "write_forbidden"})
                return False
            return True

        @_traced_request
        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if parsed.path in {"/", "/dashboard"}:
                auth_enabled = bool(configured_token(config, "write") or configured_token(config, "read"))
                self._send_html(200, render_dashboard(store, config, utc_now(), include_data=not auth_enabled))
                return
            allocation_lookup = parsed.path.startswith("/v1/allocations/") and len(parsed.path.split("/")) == 4
            path_parts = parsed.path.strip("/").split("/")
            series_lookup = len(path_parts) == 5 and path_parts[:2] == ["v1", "seats"] and path_parts[4] == "series"
            seat_lookup = len(path_parts) == 4 and path_parts[:2] == ["v1", "seats"]
            entitlement_lookup = len(path_parts) == 3 and path_parts[:2] == ["v1", "entitlements"]
            if (
                parsed.path
                not in {
                    "/v1/status",
                    "/v1/availability",
                    "/v1/forecast",
                    "/v1/calibration",
                    "/v1/seats",
                    "/v1/snapshots",
                    "/v1/history",
                    "/v1/quotas",
                    "/v1/config",
                    "/v1/probes",
                    "/v1/metrics",
                    "/v1/allocations",
                    "/v1/entitlements",
                    "/v1/portfolio/members",
                    "/v1/portfolio/events",
                    "/v1/catalog/snapshots",
                    "/v1/catalog/candidates",
                    "/v1/catalog/diff",
                }
                and not allocation_lookup
                and not series_lookup
                and not seat_lookup
                and not entitlement_lookup
            ):
                self._send_json(404, {"error": "not_found"})
                return
            if not self._read_allowed():
                self._send_json(401, {"error": "unauthorized"})
                return
            now = utc_now()
            tenant_id, member_id = caller_principal(self.headers)
            if parsed.path == "/v1/entitlements":
                self._send_json(200, entitlements_response(store, tenant_id, member_id), "private, no-cache")
                return
            if entitlement_lookup:
                entitlement_id = unquote(path_parts[2])
                document = entitlement_detail_response(store, tenant_id, member_id, entitlement_id)
                if document is None:
                    self._send_json(404, {"error": "entitlement_not_found"})
                    return
                self._send_json(200, document, "private, no-cache")
                return
            if parsed.path == "/v1/portfolio/members":
                self._send_json(200, portfolio_members_response(store, tenant_id), "private, no-cache")
                return
            if parsed.path == "/v1/portfolio/events":
                write_auth = write_authorization(config, self._credential())
                if write_auth == "unauthenticated":
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if write_auth == "forbidden":
                    self._send_json(403, {"error": "write_forbidden"})
                    return
                tenant_filter = query.get("tenant", [None])[0]
                self._send_json(200, portfolio_events_response(store, tenant_filter), "private, no-cache")
                return
            if parsed.path == "/v1/catalog/snapshots":
                self._send_json(200, catalog_snapshots_response(store), "private, no-cache")
                return
            if parsed.path == "/v1/catalog/candidates":
                response, status_code, error = catalog_candidates_response(
                    store,
                    tenant_id,
                    snapshot_value=query.get("snapshot", [None])[0],
                    member_id=member_id,
                    provider=query.get("provider", [None])[0],
                    harness=query.get("harness", [None])[0],
                )
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "private, no-cache")
                return
            if parsed.path == "/v1/catalog/diff":
                response, status_code, error = catalog_diff_response(
                    store,
                    query.get("from", [None])[0],
                    query.get("to", [None])[0],
                )
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "private, no-cache")
                return
            if parsed.path == "/v1/calibration":
                status_code, document = calibration_response(config)
                self._send_json(status_code, document, "private, no-cache")
                return
            if parsed.path == "/v1/metrics":
                metrics_document = compute_metrics(replay_from_journal(store, now), deep_validate_observations=False)
                self._send_json(200, metrics_document, "private, no-cache")
                return
            if parsed.path == "/v1/status":
                document = status_document(store, config)
                record_decision(store, parsed.path, document, now)
                self._send_json(200, document)
                return
            if parsed.path == "/v1/quotas":
                self._send_json(200, quotas_document(store, config), "private, no-cache")
                return
            if parsed.path == "/v1/seats":
                self._send_json(200, seats_document(store, config), "private, no-cache")
                return
            if parsed.path == "/v1/config":
                self._send_json(200, config_document(config_path), "private, no-cache")
                return
            if parsed.path == "/v1/probes":
                self._send_json(200, probes_document(), "private, max-age=60")
                return
            if parsed.path == "/v1/allocations":
                status_filter = query.get("status", [None])[0]
                if status_filter is not None and status_filter not in {"active", "released", "expired"}:
                    self._send_json(
                        400, {"error": "invalid_status_filter", "detail": "status must be active, released, or expired"}
                    )
                    return
                self._send_json(
                    200,
                    allocations_document(
                        store,
                        now,
                        provider=query.get("provider", [None])[0],
                        account=query.get("account", [None])[0],
                        seat=query.get("seat", [None])[0],
                        consumer=query.get("consumer", [None])[0],
                        status=status_filter,
                    ),
                    "no-store",
                )
                return
            if seat_lookup:
                provider = unquote(path_parts[2])
                seat = unquote(path_parts[3])
                account = query.get("account", [None])[0]
                key, identity_error = resolve_identity_key(store, config, provider, seat, account)
                if identity_error:
                    self._send_json(400, {"error": "ambiguous_seat_account", "detail": identity_error})
                    return
                seat_config = seat_config_map(store, config).get(key)
                if seat_config is None:
                    self._send_json(404, {"error": "seat_not_found"})
                    return
                seat_document = seat_detail_document(store, seat_config, key, now)
                consumers = seat_consumers_document(store, seat_config, key, now)
                if consumers is not None:
                    seat_document["consumers"] = consumers
                self._send_json(200, seat_document, "private, no-cache")
                return
            if series_lookup:
                provider = unquote(path_parts[2])
                seat = unquote(path_parts[3])
                account = query.get("account", [None])[0]
                key, identity_error = resolve_identity_key(store, config, provider, seat, account)
                if identity_error:
                    self._send_json(400, {"error": "ambiguous_seat_account", "detail": identity_error})
                    return
                resolved_provider, resolved_account, resolved_seat = key
                if not store.observations_for_identity(resolved_provider, resolved_account, resolved_seat) and (
                    resolved_provider,
                    resolved_account,
                    resolved_seat,
                ) not in {(s["provider"], s.get("account"), s["seat"]) for s in config.get("seats", [])}:
                    self._send_json(404, {"error": "seat_not_found"})
                    return
                try:
                    from_dt = parse_range_param(query.get("from", [None])[0], "from")
                    to_dt = parse_range_param(query.get("to", [None])[0], "to")
                    bucket_seconds = parse_bucket_seconds(query.get("bucket", [None])[0])
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_time_range", "detail": str(exc)})
                    return
                if from_dt and to_dt and from_dt > to_dt:
                    self._send_json(400, {"error": "invalid_time_range", "detail": "from must not be after to"})
                    return
                document = series_document(
                    store,
                    resolved_provider,
                    resolved_account,
                    resolved_seat,
                    window_filter=query.get("window", [None])[0],
                    from_dt=from_dt,
                    to_dt=to_dt,
                    bucket_seconds=bucket_seconds,
                )
                self._send_json(200, document, "private, no-cache")
                return
            if parsed.path == "/v1/snapshots":
                try:
                    at = parse_range_param(query.get("at", [None])[0], "at")
                    from_dt = parse_range_param(query.get("from", [None])[0], "from")
                    to_dt = parse_range_param(query.get("to", [None])[0], "to")
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_time_range", "detail": str(exc)})
                    return
                if at is not None and (from_dt is not None or to_dt is not None):
                    self._send_json(
                        400,
                        {"error": "invalid_time_range", "detail": "at cannot be combined with from/to"},
                    )
                    return
                if from_dt and to_dt and from_dt > to_dt:
                    self._send_json(400, {"error": "invalid_time_range", "detail": "from must not be after to"})
                    return
                self._send_json(
                    200, snapshots_document(store, config, at=at, from_dt=from_dt, to_dt=to_dt), "private, no-cache"
                )
                return
            if parsed.path == "/v1/history":
                try:
                    from_dt = parse_range_param(query.get("from", [None])[0], "from")
                    to_dt = parse_range_param(query.get("to", [None])[0], "to")
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_time_range", "detail": str(exc)})
                    return
                self._send_json(
                    200,
                    history_document(
                        store,
                        provider=query.get("provider", [None])[0],
                        seat=query.get("seat", [None])[0],
                        account=query.get("account", [None])[0],
                        signal_type=query.get("signal", [None])[0] or query.get("type", [None])[0],
                        from_dt=from_dt,
                        to_dt=to_dt,
                    ),
                    "private, no-cache",
                )
                return
            if allocation_lookup:
                allocation_id = unquote(parsed.path.rsplit("/", 1)[1])
                document = store.get_allocation(allocation_id, now)
                if document is None:
                    self._send_json(404, {"error": "allocation_not_found"})
                    return
                self._send_json(200, document, "private, no-cache")
                return
            if parsed.path == "/v1/availability":
                provider = query.get("provider", [None])[0]
                seat = query.get("seat", [None])[0]
                account = query.get("account", [None])[0]
                if not provider or not seat:
                    self._send_json(400, {"error": "provider_and_seat_required"})
                    return
                key, identity_error = resolve_identity_key(store, config, provider, seat, account)
                if identity_error:
                    self._send_json(400, {"error": "ambiguous_seat_account", "detail": identity_error})
                    return
                resolved_provider, resolved_account, resolved_seat = key
                response = availability_response(store, config, resolved_provider, resolved_seat, resolved_account, now)
                max_age = 0
                if response["freshness"]["fresh"]:
                    stale_after = parse_time(response["freshness"]["stale_after"], "freshness.stale_after")
                    max_age = max(0, min(60, int((stale_after - now).total_seconds())))
                cache_control = f"private, max-age={max_age}" if max_age else "private, no-cache"
                record_decision(store, parsed.path, response, now)
                self._send_json(200, response, cache_control)
                return
            horizon = query.get("horizon", ["24h"])[0]
            try:
                horizon_seconds = parse_horizon(horizon)
            except ValueError as exc:
                self._send_json(400, {"error": "invalid_horizon", "detail": str(exc)})
                return
            window = query.get("window", [None])[0]
            window_seconds = None
            if window:
                try:
                    window_seconds = parse_horizon(window)
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_window", "detail": str(exc)})
                    return
            document = forecast_document(store, config, horizon_seconds, now, window_seconds)
            record_decision(store, parsed.path, document, now)
            self._send_json(200, document, "private, max-age=15")

        @_traced_request
        def do_POST(self):
            parsed = urlsplit(self.path)
            allocation_parts = parsed.path.strip("/").split("/")
            path_parts = allocation_parts
            allocation_action = (
                allocation_parts[3]
                if len(allocation_parts) == 4 and allocation_parts[:2] == ["v1", "allocations"]
                else None
            )
            allocation_post = allocation_action in {"release", "consumption", "fit"}
            entitlement_revoke = (
                len(path_parts) == 4 and path_parts[:2] == ["v1", "entitlements"] and path_parts[3] == "revoke"
            )
            if (
                parsed.path
                not in {
                    "/v1/observations",
                    "/v1/observations/annotate",
                    "/v1/pick",
                    "/v1/preflight",
                    "/v1/agents/status",
                    "/v1/collect",
                    "/v1/catalog/import",
                    "/v1/catalog/overrides",
                }
                and not allocation_post
                and not entitlement_revoke
            ):
                self._send_json(404, {"error": "not_found"})
                return
            if entitlement_revoke:
                if not self._write_guard():
                    return
                tenant_id, member_id = caller_principal(self.headers)
                entitlement_id = unquote(path_parts[2])
                response, status_code, error = revoke_entitlement_response(
                    store, tenant_id, entitlement_id, actor_member_id=member_id
                )
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "no-store")
                return
            if parsed.path == "/v1/catalog/overrides":
                if not self._write_guard():
                    return
                document = self._read_json_body()
                if document is None:
                    return
                caller_tenant_id, _ = caller_principal(self.headers)
                response, status_code, error = append_catalog_override_document(
                    store, document, tenant_id=caller_tenant_id
                )
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "no-store")
                return
            if parsed.path == "/v1/catalog/import":
                if not self._write_guard():
                    return
                document = self._read_json_body()
                if document is None:
                    return
                response, status_code, error = import_catalog_document(store, document)
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "no-store")
                return
            if parsed.path == "/v1/observations/annotate":
                if not self._write_guard():
                    return
                document = self._read_json_body()
                if document is None:
                    return
                errors = validate_annotate_request(document)
                if errors:
                    self._send_json(400, {"error": "invalid_annotation_request", "details": errors})
                    return
                annotated = store.annotate_observation(document["observation_id"], document["note"])
                if not annotated:
                    self._send_json(404, {"error": "observation_not_found"})
                    return
                self._send_json(
                    201,
                    {
                        "schema_version": "metewright.annotation.v1",
                        "observation_id": document["observation_id"],
                        "note": document["note"],
                    },
                    "no-store",
                )
                return
            if parsed.path == "/v1/agents/status":
                if not self._read_allowed():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                document = self._read_json_body()
                if document is None:
                    return
                errors = validate_required(document)
                if errors:
                    self._send_json(422, {"error": "invalid_required_agents", "details": errors})
                    return
                self._send_json(200, agents_status_document(store, config, document, utc_now()), "no-store")
                return
            if parsed.path == "/v1/collect":
                if not self._write_guard():
                    return
                body = {}
                if self.headers.get("Content-Length"):
                    body = self._read_json_body()
                    if body is None:
                        return
                if not isinstance(body, dict):
                    self._send_json(
                        400, {"error": "invalid_collect_request", "details": ["body must be a JSON object"]}
                    )
                    return
                probe_name = body.get("probe")
                if probe_name is not None and not isinstance(probe_name, str):
                    self._send_json(400, {"error": "invalid_collect_request", "details": ["probe must be a string"]})
                    return
                try:
                    result = collect_now(store, config, probe_name)
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_collect_request", "details": [str(exc)]})
                    return
                self._send_json(200, result, "no-store")
                return
            if parsed.path == "/v1/preflight":
                if not self._read_allowed():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                document = self._read_json_body()
                if document is None:
                    return
                errors = validate_preflight_request(document)
                if errors:
                    self._send_json(422, {"error": "invalid_preflight_request", "details": errors})
                    return
                preflight_now = utc_now()
                preflight = preflight_document(store, config, document, preflight_now)
                record_decision(store, parsed.path, preflight, preflight_now)
                self._send_json(200, preflight, "no-store")
                return

            if parsed.path == "/v1/pick":
                document = self._read_json_body()
                if document is None:
                    return
                if isinstance(document, dict) and document.get("lease") is not None:
                    write_auth = write_authorization(config, self._credential())
                    if write_auth == "unauthenticated":
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    if write_auth == "forbidden":
                        self._send_json(403, {"error": "write_forbidden"})
                        return
                elif not self._read_allowed():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                errors = validate_pick_request(document)
                if errors:
                    self._send_json(422, {"error": "invalid_pick_request", "details": errors})
                    return
                pick_now = utc_now()
                pick = pick_document(store, config, document, pick_now)
                record_decision(store, parsed.path, pick, pick_now)
                self._send_json(200, pick, "no-store")
                return

            if allocation_action in {"release", "consumption", "fit"}:
                write_auth = write_authorization(config, self._credential())
                if write_auth == "unauthenticated":
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if write_auth == "forbidden":
                    self._send_json(403, {"error": "write_forbidden"})
                    return
                allocation_id = unquote(allocation_parts[2])
                now = utc_now()
                if allocation_action == "release":
                    result = store.release_lease(allocation_id, now)
                    if result is None:
                        self._send_json(404, {"error": "allocation_not_found"})
                        return
                    self._send_json(200, result, "no-store")
                    return
                document = self._read_json_body()
                if document is None:
                    return
                if allocation_action == "fit":
                    errors = validate_fit_report(document)
                    if errors:
                        self._send_json(422, {"error": "invalid_fit_report", "details": errors})
                        return
                    allocation = store.get_allocation(allocation_id, now)
                    if allocation is None:
                        self._send_json(404, {"error": "allocation_not_found"})
                        return
                    observation = fit_observation(allocation, document, now)
                    errors = validate_observation(observation)
                    if errors:
                        self._send_json(422, {"error": "invalid_fit_report", "details": errors})
                        return
                    try:
                        result = store.ingest(observation)
                    except IdempotencyConflictError:
                        self._send_json(409, {"error": "idempotency_conflict"})
                        return
                    self._send_json(
                        200 if result["duplicate"] else 201,
                        {
                            "schema_version": "metewright.fit-report.v1",
                            "status": "duplicate" if result["duplicate"] else "ingested",
                            "observation_id": observation["observation_id"],
                            "allocation_id": allocation_id,
                            "identity": allocation["lease"]["identity"],
                            "provenance": observation["provenance"],
                            "signal": observation["signal"],
                            "observed_at": observation["observed_at"],
                            "stale_after": observation["stale_after"],
                            **result,
                        },
                        "no-store",
                    )
                    return
                errors = validate_consumption_report(document)
                if errors:
                    self._send_json(422, {"error": "invalid_consumption_report", "details": errors})
                    return
                report = dict(document)
                report.setdefault("reported_at", format_time(now))
                result = store.record_consumption(allocation_id, report)
                if result is None:
                    self._send_json(404, {"error": "allocation_not_found"})
                    return
                self._send_json(201, result, "no-store")
                return

            write_auth = write_authorization(config, self._credential())
            if write_auth == "unauthenticated":
                self._send_json(401, {"error": "unauthorized"})
                return
            if write_auth == "forbidden":
                self._send_json(403, {"error": "write_forbidden"})
                return
            document = self._read_json_body()
            if document is None:
                return
            document = sanitize_observation(document)
            errors = validate_observation(document)
            if errors:
                self._send_json(422, {"error": "invalid_observation", "details": errors})
                return
            try:
                result = store.ingest(document)
            except IdempotencyConflictError:
                self._send_json(409, {"error": "idempotency_conflict"})
                return
            self._send_json(
                200 if result["duplicate"] else 201,
                {"status": "duplicate" if result["duplicate"] else "ingested", **result},
                "no-store",
            )

        @_traced_request
        def do_PUT(self):
            parsed = urlsplit(self.path)
            if parsed.path not in {
                "/v1/seats",
                "/v1/config",
                "/v1/portfolio/members",
                "/v1/portfolio/entitlements",
            }:
                self._send_json(404, {"error": "not_found"})
                return
            if not self._write_guard():
                return
            document = self._read_json_body()
            if document is None:
                return
            if parsed.path == "/v1/portfolio/members":
                _, member_id = caller_principal(self.headers)
                response, status_code, error = register_portfolio_member(store, document, actor_member_id=member_id)
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "no-store")
                return
            if parsed.path == "/v1/portfolio/entitlements":
                _, member_id = caller_principal(self.headers)
                response, status_code, error = register_portfolio_entitlement(
                    store, document, actor_member_id=member_id
                )
                if error is not None:
                    self._send_json(status_code, error)
                    return
                self._send_json(status_code, response, "no-store")
                return
            if parsed.path == "/v1/config":
                if not isinstance(document, dict):
                    self._send_json(400, {"error": "invalid_config", "details": ["body must be a JSON object"]})
                    return
                if config_path is None:
                    self._send_json(
                        409,
                        {
                            "error": "config_not_persisted",
                            "detail": "server was started without a config path",
                        },
                    )
                    return
                try:
                    normalized = save_config(config_path, document)
                except ValueError as exc:
                    self._send_json(422, {"error": "invalid_config", "details": [str(exc)]})
                    return
                except OSError as exc:
                    self._send_json(409, {"error": "config_not_writable", "detail": str(exc)})
                    return
                config.clear()
                config.update(normalized)
                self._send_json(
                    200,
                    {
                        "schema_version": "metewright.config-update.v1",
                        "status": "applied",
                        "path": str(Path(config_path).expanduser()),
                        "seats": len(normalized.get("seats", [])),
                        "applied_immediately": [
                            "seats",
                            "probes",
                            "capability_matrix",
                            "alerts",
                            "service.auth",
                        ],
                        "restart_required_for": [
                            "store",
                            "ship",
                            "retention",
                            "service.host",
                            "service.port",
                            "service.allow_remote",
                            "service.tls_terminating_proxy",
                        ],
                    },
                    "no-store",
                )
                return
            response, status_code, error = register_seat(store, config, document)
            if error is not None:
                self._send_json(status_code, error)
                return
            self._send_json(status_code, response, "no-store")

        @_traced_request
        def do_DELETE(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            path_parts = parsed.path.strip("/").split("/")
            if not (len(path_parts) == 4 and path_parts[:2] == ["v1", "seats"]):
                self._send_json(404, {"error": "not_found"})
                return
            if not self._write_guard():
                return
            provider = unquote(path_parts[2])
            seat = unquote(path_parts[3])
            account = query.get("account", [None])[0]
            response, status_code, error = disable_seat(store, config, provider, seat, account)
            if error is not None:
                self._send_json(status_code, error)
                return
            self._send_json(status_code, response, "no-store")

    return MetewrightHandler


def serve(store, config, host: str, port: int, config_path=None):
    # ThreadingHTTPServer: one slow endpoint (a metrics computation over a
    # large journal, a history export) must never block the rest of the
    # surface — picks, status, collector writes. ThreadingHTTPServer spawns a
    # daemon thread per connection; store access is serialized inside the
    # store implementations, so concurrent requests stay correct.
    server = ThreadingHTTPServer((host, port), make_handler(store, config, config_path=config_path))
    actual_host, actual_port = server.server_address[:2]
    print(f"metewright serving http://{actual_host}:{actual_port}", flush=True)
    log.info("metewright serving http://%s:%s", actual_host, actual_port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
