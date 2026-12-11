import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from metewright.agents import agents_status_document, validate_required
from metewright.api import (
    availability_response,
    forecast_document,
    parse_horizon,
    pick_document,
    resolve_identity_key,
    validate_consumption_report,
    validate_pick_request,
)
from metewright.dashboard import render_dashboard
from metewright.derive import format_time, parse_time, utc_now
from metewright.seats import (
    disable_seat,
    disabled_identity_keys,
    effective_config,
    hard_delete_seat,
    known_seat,
    registry_document,
    upsert_seat,
    validate_annotation,
    validate_seat_document,
)
from metewright.security import (
    configured_token,
    read_authorized,
    redact_text,
    sanitize_observation,
    write_authorization,
)
from metewright.service import status_document
from metewright.store import IdempotencyConflictError
from metewright.validation import validate_observation

MAX_BODY_BYTES = 1024 * 1024


def make_handler(store, boot_config):
    def current_config():
        # config.json is the boot source; the store-backed seat registry overlays it per request so
        # API writes are visible immediately and survive restart (gh-111).
        return effective_config(boot_config, store)

    class MetewrightHandler(BaseHTTPRequestHandler):
        server_version = "metewright/0.1"

        def _send_json(self, status_code: int, payload: dict, cache_control: str | None = None):
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if cache_control is not None:
                self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status_code: int, body: str):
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

        def _read_allowed(self):
            return read_authorized(boot_config, self.headers.get("Authorization"))

        def _write_denied(self):
            write_auth = write_authorization(boot_config, self.headers.get("Authorization"))
            if write_auth == "unauthenticated":
                self._send_json(401, {"error": "unauthorized"})
                return True
            if write_auth == "forbidden":
                self._send_json(403, {"error": "write_forbidden"})
                return True
            return False

        def _seat_upsert(self):
            if self._write_denied():
                return
            document = self._read_json_body()
            if document is None:
                return
            errors = validate_seat_document(document)
            if errors:
                self._send_json(400, {"error": "invalid_seat", "details": errors})
                return
            record = upsert_seat(store, boot_config, document)
            created = record.pop("created")
            self._send_json(201 if created else 200, {"status": "created" if created else "updated", "seat": record})

        def _annotate(self):
            if self._write_denied():
                return
            document = self._read_json_body()
            if document is None:
                return
            errors = validate_annotation(document)
            if errors:
                self._send_json(400, {"error": "invalid_annotation", "details": errors})
                return
            if not store.observation_exists(document["observation_id"]):
                self._send_json(404, {"error": "observation_not_found"})
                return
            annotation = store.add_annotation(
                document["observation_id"], redact_text(document["note"].strip()), document.get("author")
            )
            self._send_json(201, {"status": "annotated", "annotation": annotation}, "no-store")

        def do_PUT(self):
            if urlsplit(self.path).path == "/v1/seats":
                self._seat_upsert()
                return
            self._send_json(404, {"error": "not_found"})

        def do_DELETE(self):
            parsed = urlsplit(self.path)
            parts = parsed.path.strip("/").split("/")
            if len(parts) != 4 or parts[:2] != ["v1", "seats"]:
                # The observation journal is append-only by design (trigger-enforced); there is no
                # DELETE /v1/observations/{id}. Retention pruning is the only sanctioned removal path.
                if parts[:2] == ["v1", "observations"]:
                    self._send_json(405, {"error": "journal_append_only"})
                else:
                    self._send_json(404, {"error": "not_found"})
                return
            if self._write_denied():
                return
            query = parse_qs(parsed.query)
            provider, seat = unquote(parts[2]), unquote(parts[3])
            account = query.get("account", [None])[0] or None
            hard = query.get("hard", ["false"])[0].lower() in {"1", "true", "yes"}
            if not known_seat(store, boot_config, provider, account, seat):
                self._send_json(404, {"error": "seat_not_found"})
                return
            if hard:
                deleted, reason = hard_delete_seat(store, provider, account, seat)
                if not deleted:
                    self._send_json(409, {"error": reason})
                    return
                self._send_json(
                    200, {"status": "deleted", "identity": {"provider": provider, "account": account, "seat": seat}}
                )
                return
            record = disable_seat(store, boot_config, provider, account, seat)
            record.pop("created", None)
            self._send_json(200, {"status": "disabled", "seat": record})

        def do_GET(self):
            parsed = urlsplit(self.path)
            config = current_config()
            query = parse_qs(parsed.query)
            if parsed.path in {"/", "/dashboard"}:
                auth_enabled = bool(configured_token(config, "write") or configured_token(config, "read"))
                self._send_html(200, render_dashboard(store, config, utc_now(), include_data=not auth_enabled))
                return
            allocation_lookup = parsed.path.startswith("/v1/allocations/") and len(parsed.path.split("/")) == 4
            read_paths = {
                "/v1/status",
                "/v1/availability",
                "/v1/forecast",
                "/v1/seats/registry",
                "/v1/observations/annotations",
            }
            if parsed.path not in read_paths and not allocation_lookup:
                self._send_json(404, {"error": "not_found"})
                return
            if not self._read_allowed():
                self._send_json(401, {"error": "unauthorized"})
                return
            now = utc_now()
            if parsed.path == "/v1/seats/registry":
                self._send_json(200, registry_document(store, config), "no-store")
                return
            if parsed.path == "/v1/observations/annotations":
                observation_id = query.get("observation_id", [None])[0]
                annotations = store.annotations(observation_id)
                self._send_json(
                    200,
                    {
                        "schema_version": "metewright.annotations.v1",
                        "count": len(annotations),
                        "annotations": annotations,
                    },
                    "no-store",
                )
                return
            if parsed.path == "/v1/status":
                self._send_json(200, status_document(store, config))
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
                if key in disabled_identity_keys(store):
                    self._send_json(
                        410,
                        {
                            "error": "seat_disabled",
                            "identity": {
                                "provider": resolved_provider,
                                "account": resolved_account,
                                "seat": resolved_seat,
                            },
                        },
                    )
                    return
                response = availability_response(store, config, resolved_provider, resolved_seat, resolved_account, now)
                max_age = 0
                if response["freshness"]["fresh"]:
                    stale_after = parse_time(response["freshness"]["stale_after"], "freshness.stale_after")
                    max_age = max(0, min(60, int((stale_after - now).total_seconds())))
                cache_control = f"private, max-age={max_age}" if max_age else "private, no-cache"
                self._send_json(200, response, cache_control)
                return
            horizon = query.get("horizon", ["24h"])[0]
            try:
                horizon_seconds = parse_horizon(horizon)
            except ValueError as exc:
                self._send_json(400, {"error": "invalid_horizon", "detail": str(exc)})
                return
            self._send_json(200, forecast_document(store, config, horizon_seconds, now), "private, max-age=15")

        def do_POST(self):
            parsed = urlsplit(self.path)
            allocation_parts = parsed.path.strip("/").split("/")
            allocation_action = (
                allocation_parts[3]
                if len(allocation_parts) == 4 and allocation_parts[:2] == ["v1", "allocations"]
                else None
            )
            allocation_post = allocation_action in {"release", "consumption"}
            if parsed.path == "/v1/seats":
                self._seat_upsert()
                return
            if parsed.path == "/v1/observations/annotate":
                self._annotate()
                return
            config = current_config()
            if parsed.path not in {"/v1/observations", "/v1/pick", "/v1/agents/status"} and not allocation_post:
                self._send_json(404, {"error": "not_found"})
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
            if parsed.path == "/v1/pick":
                document = self._read_json_body()
                if document is None:
                    return
                if isinstance(document, dict) and document.get("lease") is not None:
                    write_auth = write_authorization(config, self.headers.get("Authorization"))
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
                self._send_json(200, pick_document(store, config, document, utc_now()), "no-store")
                return

            if allocation_action in {"release", "consumption"}:
                write_auth = write_authorization(config, self.headers.get("Authorization"))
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

            write_auth = write_authorization(config, self.headers.get("Authorization"))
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

    return MetewrightHandler


def serve(store, config, host: str, port: int):
    server = HTTPServer((host, port), make_handler(store, config))
    actual_host, actual_port = server.server_address[:2]
    print(f"metewright serving http://{actual_host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
