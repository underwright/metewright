#!/usr/bin/env python3
"""Post-deploy validator for cross-host observation shipping (gh-66).

Cases:
  1. positive: `metewright ship` POSTs all journaled observations to the sink
     endpoint with node identity + ship schema, and advances the cursor.
  2. negative: a sink that dies mid-ship leaves unshipped rows queued — the
     next ship re-sends the same idempotency keys and the sink ends with each
     key exactly once (outbox retry, no server-side duplicates after dedup).
  3. positive: a second ship with no new observations sends nothing.

Requirements: metewright installed (pip install -e .) — run from the repo root.
Exits non-zero on any failure.
"""

import json
import subprocess
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


class Sink:
    def __init__(self, fail_after: int | None = None):
        self.batches = []
        self.requests = 0
        self.fail_after = fail_after

        sink = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                sink.requests += 1
                if sink.fail_after is not None and sink.requests > sink.fail_after:
                    self.send_response(500)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", 0))
                sink.batches.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def observations(self):
        return [obs for batch in self.batches for obs in batch["observations"]]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def main() -> int:
    try:
        from metewright.probes import base_observation
        from metewright.store import ObservationStore
    except ImportError:
        print("FAIL metewright package not importable; run from the repo root with the venv active")
        return 1

    tmp = tempfile.mkdtemp()
    db = str(Path(tmp) / "mw.db")
    cfg_path = Path(tmp) / "config.json"
    cfg_path.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}))

    store = ObservationStore(db)
    keys = []
    for index in range(5):
        obs = base_observation(
            {"provider": "testp", "account": "a1", "seat": "s1", "node": "alandennis", "harness": "test"},
            {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available"}},
            "probe",
            "ship-test",
        )
        obs["idempotency_key"] = f"ship-test/{uuid.uuid4()}"
        keys.append(obs["idempotency_key"])
        store.ingest(obs)
    store.close()

    mw = [sys.executable, "-m", "metewright.cli"]

    # 1. positive: ship to a healthy sink delivers every observation with node identity.
    sink = Sink()
    proc = subprocess.run(
        mw + ["ship", "--db", db, "--config", str(cfg_path), "--endpoint", f"http://127.0.0.1:{sink.port}"],
        capture_output=True,
        text=True,
    )
    out = json.loads(proc.stdout) if proc.returncode == 0 else {}
    received = sink.observations()
    sink.close()
    check(
        "positive: ship delivers all observations with node identity and ship schema",
        proc.returncode == 0
        and out.get("shipped") == 5
        and len(received) == 5
        and all(obs["identity"]["observer"]["node"] == "alandennis" for obs in received)
        and all(batch["schema_version"] == "metewright.observation-batch.v1" for batch in sink.batches)
        and out.get("node") == "alandennis",
        f"shipped={out.get('shipped')} received={len(received)}",
    )

    # 2. negative: sink dies after the first batch; retry re-ships with dedup.
    db2 = str(Path(tmp) / "mw2.db")
    store = ObservationStore(db2)
    for index in range(4):
        obs = base_observation(
            {"provider": "testp", "account": "a1", "seat": "s1", "node": "minipc", "harness": "test"},
            {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available"}},
            "probe",
            "ship-test",
        )
        obs["idempotency_key"] = f"ship-test-2/{index}"
        store.ingest(obs)
    store.close()

    flaky = Sink(fail_after=1)
    endpoint = f"http://127.0.0.1:{flaky.port}"
    proc = subprocess.run(
        mw
        + [
            "ship",
            "--db",
            db2,
            "--config",
            str(cfg_path),
            "--endpoint",
            endpoint,
            "--batch-size",
            "2",
        ],
        capture_output=True,
        text=True,
    )
    out = json.loads(proc.stdout)
    first_failure = proc.returncode == 2 and out["status"] == "error" and out["shipped"] == 2

    # Same sink back up — the cursor keyed to this endpoint picks up where it left off.
    flaky.fail_after = None
    flaky.batches.clear()
    proc = subprocess.run(
        mw
        + [
            "ship",
            "--db",
            db2,
            "--config",
            str(cfg_path),
            "--endpoint",
            endpoint,
            "--batch-size",
            "2",
        ],
        capture_output=True,
        text=True,
    )
    out2 = json.loads(proc.stdout) if proc.returncode == 0 else {}
    received2 = list(flaky.observations())
    check(
        "negative: mid-ship failure leaves the rest queued; retry ships exactly the remainder",
        first_failure
        and proc.returncode == 0
        and out2.get("shipped") == 2
        and {obs["idempotency_key"] for obs in received2} == {"ship-test-2/2", "ship-test-2/3"},
        (
            f"first_shipped={out.get('shipped')} retry={out2.get('shipped')} "
            f"keys={sorted(o['idempotency_key'] for o in received2)}"
        ),
    )

    # 3. positive: no new observations → nothing sent (same endpoint, cursor caught up).
    flaky.batches.clear()
    proc = subprocess.run(
        mw + ["ship", "--db", db2, "--config", str(cfg_path), "--endpoint", endpoint],
        capture_output=True,
        text=True,
    )
    out3 = json.loads(proc.stdout) if proc.returncode == 0 else {}
    flaky.close()
    check(
        "positive: second ship with no new observations sends nothing",
        proc.returncode == 0 and out3.get("shipped") == 0 and not flaky.batches,
        f"shipped={out3.get('shipped')}",
    )

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} ship validation case(s) failed")
        return 1
    print("PASS: all ship validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
