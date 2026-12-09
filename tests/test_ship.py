"""Cross-host ship/outbox unit tests (gh-66)."""

import json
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


def test_ship_follows_leader_redirect(tmp_path):
    """HA standby answers 503 not-leader with leader_url — ship follows it."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from metewright.ship import ship_observations

    landed = []

    class LeaderHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            landed.append(len(self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *a):
            pass

    leader = HTTPServer(("127.0.0.1", 0), LeaderHandler)
    leader_url = f"http://127.0.0.1:{leader.server_port}"

    class StandbyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            self.send_response(503)
            self.end_headers()
            body = json.dumps({"error": "not leader", "leader_url": leader_url}).encode()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    standby = HTTPServer(("127.0.0.1", 0), StandbyHandler)
    for server in (leader, standby):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    try:
        summary = ship_observations(store, f"http://127.0.0.1:{standby.server_port}/v1/observations")
    finally:
        for server in (leader, standby):
            server.shutdown()
    assert summary["status"] == "ok" and summary["shipped"] == 1
    assert summary["endpoint"] == leader_url + "/v1/observations"
    assert landed  # the POST actually landed on the leader, not the standby


def test_ship_retries_transient_500(tmp_path):
    """Intermittent 5xx on the sink gets a backoff retry, not a failed run."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from metewright.ship import ship_observations

    calls = []

    class FlakyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            calls.append(1)
            if len(calls) <= 2:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b'{"error":"observation ingest failed"}')
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), FlakyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    try:
        summary = ship_observations(store, f"http://127.0.0.1:{server.server_port}/v1/observations")
    finally:
        server.shutdown()
    assert summary["status"] == "ok" and summary["shipped"] == 1
    assert len(calls) == 3


def test_ship_gives_up_on_persistent_500(tmp_path):
    """A persistently failing sink still errors the run after retries."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from metewright.ship import ship_observations

    calls = []

    class DownHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            calls.append(1)
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b'{"error":"observation ingest failed"}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), DownHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    try:
        summary = ship_observations(store, f"http://127.0.0.1:{server.server_port}/v1/observations")
    finally:
        server.shutdown()
    assert summary["status"] == "error" and len(calls) == 4


def test_ship_falls_back_to_next_endpoint_when_member_down(tmp_path):
    """A fully-offline member does not starve shipping: the next endpoint delivers."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from metewright.ship import ship_observations

    landed = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            landed.append(len(self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *a):
            pass

    live = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=live.serve_forever, daemon=True).start()
    dead = HTTPServer(("127.0.0.1", 0), Handler)
    dead_port = dead.server_port
    dead.server_close()  # reserve a port that nothing listens on

    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    try:
        summary = ship_observations(
            store,
            [
                f"http://127.0.0.1:{dead_port}/v1/observations",
                f"http://127.0.0.1:{live.server_port}/v1/observations",
            ],
            timeout=5,
        )
    finally:
        live.shutdown()
    assert summary["status"] == "ok" and summary["shipped"] == 1
    assert summary["endpoint"] == f"http://127.0.0.1:{live.server_port}/v1/observations"
    assert summary["failed_members"][0]["endpoint"] == f"http://127.0.0.1:{dead_port}/v1/observations"
    assert landed


def test_ship_all_endpoints_down_keeps_journal(tmp_path):
    """Every member offline fails the run but leaves the journal queued."""
    import socket

    from metewright.ship import ship_observations

    dead_ports = []
    for _ in range(2):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_ports.append(sock.getsockname()[1])
        sock.close()

    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs())
    summary = ship_observations(
        store,
        [f"http://127.0.0.1:{p}/v1/observations" for p in dead_ports],
        timeout=2,
    )
    assert summary["status"] == "error"
    assert len(summary["attempts"]) == 2
    assert store.observation_count() == 1  # nothing dropped


def test_ship_high_water_tracks_furthest_sink(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    assert store.ship_high_water() == 0
    store.advance_ship_cursor("http://a", 5)
    store.advance_ship_cursor("http://b", 9)
    assert store.ship_high_water() == 9


def test_ship_config_endpoints_list_validated(tmp_path):
    import json

    good = tmp_path / "multi.json"
    good.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "seats": [],
                "ship": {"endpoints": ["http://a:8741/v1/observations", "https://b:8741/v1/observations"]},
            }
        )
    )
    assert len(load_config(str(good))["ship"]["endpoints"]) == 2

    bad = tmp_path / "bad_endpoints.json"
    bad.write_text(
        json.dumps({"schema_version": "metewright.config.v1", "seats": [], "ship": {"endpoints": ["ftp://x"]}})
    )
    import pytest

    with pytest.raises(ValueError, match="ship.endpoints"):
        load_config(str(bad))
