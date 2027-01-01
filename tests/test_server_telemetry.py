"""Telemetry contract tests for the HTTP surface and collect cycle.

Request instrumentation must make crash diagnosis and perf analysis possible
from stderr alone: an INFO line per request with method/path/status/duration,
a span-completion DEBUG line per request, an ERROR log with traceback plus a
500 body when a handler raises, and collect-cycle summary telemetry.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from http.server import HTTPServer

import metewright.server as server_module
from metewright.collection import collect_now
from metewright.server import make_handler
from metewright.store import SqliteStore


def _serve_in_thread(tmp_path):
    """HTTPServer bound to an ephemeral port; store is created inside the worker
    thread because sqlite connections are single-threaded by default."""
    ready = threading.Event()
    holder = {}

    def run():
        store = SqliteStore(tmp_path / "srv.db")
        server = HTTPServer(("127.0.0.1", 0), make_handler(store, {"seats": []}))
        holder["server"] = server
        holder["port"] = server.server_address[1]
        ready.set()
        server.serve_forever()
        store.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ready.wait(timeout=5)
    return holder


def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _wait_for_log_match(caplog, predicate, timeout=1.0):
    """Wait for log emission from the server thread after the client receives a response."""
    deadline = time.monotonic() + timeout
    while True:
        messages = [r.getMessage() for r in caplog.records]
        if any(predicate(message) for message in messages) or time.monotonic() >= deadline:
            return messages
        time.sleep(0.01)


def test_request_logs_method_path_status_duration(tmp_path, caplog):
    holder = _serve_in_thread(tmp_path)
    try:
        with caplog.at_level(logging.INFO, logger="metewright.server"):
            status, _ = _get(holder["port"], "/v1/status")
        assert status == 200
        messages = _wait_for_log_match(caplog, lambda m: "GET /v1/status -> 200" in m and "ms" in m)
        assert any("GET /v1/status -> 200" in m and "ms" in m for m in messages), messages
    finally:
        holder["server"].shutdown()


def test_request_span_completion_logged_at_debug(tmp_path, caplog):
    holder = _serve_in_thread(tmp_path)
    try:
        with caplog.at_level(logging.DEBUG, logger="metewright"):
            status, _ = _get(holder["port"], "/v1/status")
        assert status == 200

        def predicate(message):
            return message.startswith("span http.request ended") and "GET" in message and "/v1/status" in message

        messages = _wait_for_log_match(caplog, predicate)
        assert any(predicate(m) for m in messages), messages
    finally:
        holder["server"].shutdown()


def test_unhandled_exception_returns_500_and_logs_traceback(tmp_path, caplog, monkeypatch):
    holder = _serve_in_thread(tmp_path)
    monkeypatch.setattr(server_module, "status_document", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        with caplog.at_level(logging.INFO):
            status, body = _get(holder["port"], "/v1/status")
        assert status == 500
        assert body["error"] == "internal_error"
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("unhandled error" in r.getMessage() and "GET /v1/status" in r.getMessage() for r in errors), [
            r.getMessage() for r in caplog.records
        ]
        assert any(r.exc_info for r in errors)
    finally:
        holder["server"].shutdown()


def test_collect_cycle_logs_summary_and_span(tmp_path, caplog):
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "schema_version": "metewright.observation.v1",
                "observation_id": "obs-telemetry-0",
                "idempotency_key": "telemetry/fixture-0",
                "identity": {"provider": "fixture", "account": "lab", "seat": "alpha"},
                "provenance": {"kind": "probe", "source": "fixture"},
                "observed_at": "2026-12-12T00:00:00Z",
                "stale_after": "2999-01-01T00:00:00Z",
                "signal": {
                    "type": "quota_usage",
                    "unit": "requests",
                    "window": {"kind": "rolling", "duration": "PT5H"},
                    "facts": {"used": 1, "limit": 10, "limit_kind": "session"},
                },
            }
        )
    )
    config = {
        "seats": [
            {
                "provider": "fixture",
                "account": "lab",
                "seat": "alpha",
                "probes": [{"name": "fixture", "options": {"fixture_file": str(fixture)}}],
            }
        ]
    }
    store = SqliteStore(":memory:")
    try:
        with caplog.at_level(logging.DEBUG):
            result = collect_now(store, config)
        assert result["collections"][0]["status"] == "ok"
        messages = [r.getMessage() for r in caplog.records]
        assert any("collect cycle complete" in m and "1 task(s), 1 ok, 0 error" in m for m in messages)
        assert any(m.startswith("span collect.cycle ended") for m in messages)
    finally:
        store.close()
