#!/usr/bin/env python3
"""Alert-transition validator (gh-69): seat_state transitions fire once.

Positive: seed `unknown`, flip to `expired` -> exactly one alert hits the stub
webhook and one alert_emit row lands in the journal; alert-state ->
`constrained` also fires a `recovered` alert (constrained is a recovery
target, not an alert state).
Negative: a steady-state re-collect emits zero new alerts; a dead webhook
persists a pending delivery (logged failure) that is retried next cycle.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def collect(db, config):
    return subprocess.run(
        [*cli(), "collect", "--db", str(db), "--from-config", "--config", str(config)],
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


def journal_types(db):
    proc = subprocess.run([*cli(), "journal", "--db", str(db)], text=True, capture_output=True, timeout=30, check=False)
    return [j["observation"]["signal"]["type"] for j in json.loads(proc.stdout)]


def seat_state_fixture(path, state, key_suffix, observed_at):
    path.write_text(
        json.dumps(
            {
                "schema_version": "metewright.observation.v1",
                "observation_id": f"obs-fixture-{key_suffix}",
                "idempotency_key": f"fixture/seat-state-{key_suffix}",
                "identity": {
                    "provider": "copilot",
                    "account": "a",
                    "seat": "s",
                    "observer": {"node": "test", "harness": "fixture"},
                },
                "provenance": {"kind": "probe", "source": "fixture"},
                "observed_at": observed_at,
                "stale_after": "2099-01-01T00:00:00Z",
                "signal": {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {"state": state, "reset_at": None, "reason": f"fixture seat_state {state}"},
                },
            }
        )
    )


class WebhookSink(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        WebhookSink.received.append(json.loads(self.rfile.read(length) or b"{}"))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        pass


def start_server(port=0):
    server = HTTPServer(("127.0.0.1", port), WebhookSink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        db = tmp / "alerts.db"
        state = tmp / "kilo-state"
        fake = tmp / "kilo"
        fake.write_text(f'#!/usr/bin/env sh\ncat "{state}"\n')
        fake.chmod(0o755)
        fixture = tmp / "seat-state.json"
        seat_state_fixture(fixture, "expired", "expired", "2026-12-07T00:00:00Z")

        server = start_server()
        port = server.server_address[1]
        WebhookSink.received = []

        cfg = tmp / "config.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "alerts": {
                        "sinks": ["log", "stdout", "webhook"],
                        "webhook": {"url": f"http://127.0.0.1:{port}/alert", "timeout_seconds": 3},
                        "transitions": ["expired", "exhausted", "disabled", "recovered"],
                        "cooldown_seconds": 0,
                    },
                    "seats": [
                        {
                            "provider": "kilo",
                            "account": "a",
                            "seat": "s",
                            "probes": [{"name": "kilo-usage-probe", "options": {"probe_bin": str(fake)}}],
                        },
                        {
                            "provider": "copilot",
                            "account": "a",
                            "seat": "s",
                            "probes": [{"name": "fixture", "options": {"fixture_file": str(fixture)}}],
                        },
                    ],
                }
            )
        )

        # Seed steady state (kilo unknown; copilot fixture expired first — the
        # marker for recovered needs a prior alert-state observation).
        state.write_text("2 credentials\n")
        collect(db, cfg)

        # Case 1 (positive): unknown -> expired fires exactly once everywhere.
        state.write_text("0 credentials\n")
        transition = collect(db, cfg)
        results = json.loads(transition.stdout)
        emitted = results[0].get("alerts") or []
        alert_emit_rows = journal_types(db).count("alert_emit")
        failures += not report(
            "expired transition: one stdout alert + one webhook hit + one alert_emit row",
            len(emitted) == 1
            and emitted[0]["transition"] == "expired"
            and len(WebhookSink.received) == 1
            and WebhookSink.received[0]["to_state"] == "expired"
            and alert_emit_rows == 1,
            f"emitted={len(emitted)} webhook={len(WebhookSink.received)} journal={alert_emit_rows}",
        )

        # Case 2 (negative): steady-state re-collect emits zero new alerts.
        steady = collect(db, cfg)
        results = json.loads(steady.stdout)
        failures += not report(
            "steady-state collect emits zero new alerts",
            not results[0].get("alerts")
            and len(WebhookSink.received) == 1
            and journal_types(db).count("alert_emit") == 1,
            f"webhook={len(WebhookSink.received)}",
        )

        # Case 3 (negative): webhook down during a recovered transition ->
        # alert_emit still journaled, delivery persisted pending (not dropped).
        server.shutdown()
        server.server_close()
        seat_state_fixture(fixture, "available", "available", "2026-12-07T01:00:00Z")
        collect(db, cfg)
        from metewright.store import ObservationStore

        store = ObservationStore(str(db))
        pending = len(store.pending_alerts())
        store.close()
        emit_rows = journal_types(db).count("alert_emit")
        failures += not report(
            "dead webhook: recovered alert journaled + delivery persisted pending",
            pending == 1 and emit_rows == 2,
            f"pending={pending} alert_emit={emit_rows}",
        )

        # Recovery: webhook back up; next collect retries the pending delivery.
        server = start_server(port)
        collect(db, cfg)
        transitions_received = [p["transition"] for p in WebhookSink.received]
        store = ObservationStore(str(db))
        pending = len(store.pending_alerts())
        store.close()
        failures += not report(
            "pending alert delivered on next-cycle retry",
            "recovered" in transitions_received and pending == 0,
            f"received={transitions_received} pending={pending}",
        )

        # Case 4 (positive): alert-state -> constrained is a recovery too.
        # Drive the copilot seat back to expired first, then to constrained.
        seat_state_fixture(fixture, "expired", "expired-again", "2026-12-07T02:00:00Z")
        collect(db, cfg)
        seat_state_fixture(fixture, "constrained", "constrained", "2026-12-07T03:00:00Z")
        collect(db, cfg)
        constrained_alerts = [p for p in WebhookSink.received if p["to_state"] == "constrained"]
        failures += not report(
            "expired -> constrained fires one recovered alert",
            len(constrained_alerts) == 1 and constrained_alerts[0]["transition"] == "recovered",
            f"received={[p['to_state'] for p in WebhookSink.received]}",
        )
        server.shutdown()
        server.server_close()

    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
