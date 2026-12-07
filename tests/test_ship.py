"""Cross-host ship/outbox unit tests (gh-66)."""

import uuid

from metewright.config import load_config
from metewright.probes import base_observation
from metewright.store import ObservationStore


def _obs(node="alandennis"):
    observation = base_observation(
        {"provider": "p", "account": "a", "seat": "s", "node": node, "harness": "test"},
        {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available"}},
        "probe",
        "test",
    )
    observation["idempotency_key"] = f"ship-test/{uuid.uuid4()}"
    return observation


def test_ship_cursor_roundtrip(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    assert store.ship_cursor("http://sink") == 0
    store.advance_ship_cursor("http://sink", 7)
    assert store.ship_cursor("http://sink") == 7
    store.advance_ship_cursor("http://sink", 3)
    assert store.ship_cursor("http://sink") == 3  # cursor keys by sink, not monotone here
    assert store.ship_cursor("http://other") == 0  # per-sink isolation


def test_unshipped_observations_ordered(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    for _ in range(4):
        store.ingest(_obs())
    rows = store.unshipped_observations(0, 10)
    assert len(rows) == 4 and [r["sequence"] for r in rows] == [1, 2, 3, 4]
    rows = store.unshipped_observations(2, 10)
    assert [r["sequence"] for r in rows] == [3, 4]
    rows = store.unshipped_observations(0, 2)
    assert [r["sequence"] for r in rows] == [1, 2]
    assert store.unshipped_observations(4, 10) == []


def test_node_identity_preserved_in_payload(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs(node="minipc"))
    store.ingest(_obs(node="alandennis"))
    rows = store.unshipped_observations(0, 10)
    nodes = {row["payload"]["identity"]["observer"]["node"] for row in rows}
    assert nodes == {"minipc", "alandennis"}


def test_ship_config_validation(tmp_path):
    import json

    good = tmp_path / "good.json"
    good.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "seats": [],
                "ship": {"endpoint": "http://yoga:8740/observations", "batch_size": 100},
            }
        )
    )
    assert load_config(str(good))["ship"]["endpoint"].startswith("http")

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": [], "ship": {"endpoint": "ftp://x"}}))
    import pytest

    with pytest.raises(ValueError, match="ship.endpoint"):
        load_config(str(bad))

    bad_token = tmp_path / "bad_token.json"
    bad_token.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": [], "ship": {"token": 123}}))
    with pytest.raises(ValueError, match="ship.token"):
        load_config(str(bad_token))


def test_ship_sends_bearer_token(tmp_path):
    """ship token (config ship.token / MW_SHIP_TOKEN) rides as Authorization."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from metewright.ship import ship_observations

    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["authorization"] = self.headers.get("Authorization")
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    try:
        summary = ship_observations(store, f"http://127.0.0.1:{server.server_port}/v1/observations", token="sekrit")
    finally:
        server.shutdown()
    assert summary["status"] == "ok"
    assert seen["authorization"] == "Bearer sekrit"
