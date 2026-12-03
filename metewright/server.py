import json
from http.server import BaseHTTPRequestHandler, HTTPServer

from metewright.security import read_authorized, sanitize_observation, write_authorization
from metewright.service import status_document
from metewright.store import IdempotencyConflictError
from metewright.validation import validate_observation

MAX_BODY_BYTES = 1024 * 1024


def make_handler(store, config):
    class MetewrightHandler(BaseHTTPRequestHandler):
        server_version = "metewright/0.1"

        def _send_json(self, status_code: int, payload: dict):
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/v1/status":
                if not read_authorized(config, self.headers.get("Authorization")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                self._send_json(200, status_document(store, config))
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/v1/observations":
                self._send_json(404, {"error": "not_found"})
                return
            write_auth = write_authorization(config, self.headers.get("Authorization"))
            if write_auth == "unauthenticated":
                self._send_json(401, {"error": "unauthorized"})
                return
            if write_auth == "forbidden":
                self._send_json(403, {"error": "write_forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            try:
                document = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid_json"})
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
