#!/usr/bin/env python3
"""Validate the local-compute capacity class (gh-157).

Positive cases:
  - a node-bound `local_compute` observation is journaled (201), derives a seat
    state, and appears in /v1/status (`compute`) and /v1/availability (signals);
  - `pick` with `requirements.min_vram_bytes` selects the seat whose fresh signal
    has headroom;
  - `constraints.nodes` + `min_vram_bytes` compose: the attested node with
    headroom is eligible.
Negative cases:
  - free VRAM below the requirement excludes the seat (`free_vram_bytes_below_requirement`);
  - a node outside `constraints.nodes` is excluded even with headroom;
  - a node that stopped reporting (stale signal) derives `unknown` and is
    excluded by a compute requirement (`compute_signal_missing_or_stale`);
  - schema rejects a `local_compute` observation missing required facts;
  - pick rejects a non-positive `min_vram_bytes`;
  - the live `local-compute-probe` never reports unmeasured VRAM as free.

Usage:
  python scripts/validate_local_compute.py                 # ephemeral local server (default)
  python scripts/validate_local_compute.py --base URL      # deployed target

Requirements: the `metewright` console script for local mode (dev venv or pipx).
Deployed mode needs a write bearer in $METEWRIGHT_WRITE_TOKEN when the target
enforces auth. Fixtures: seats are registered via PUT /v1/seats under a unique
`local-validate-<run>` provider and disabled (DELETE) on teardown; the
append-only journal keeps the run's observations by design. Local mode uses a
throwaway db/config in a temp dir. Exits non-zero on any FAIL.
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GIB = 1024**3
FAILURES = 0


def report(name, ok, detail=""):
    global FAILURES
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail[:600]}" if detail and not ok else ""))
    FAILURES += not ok
    return ok


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Client:
    def __init__(self, base, token=None):
        self.base = base.rstrip("/")
        self.token = token

    def call(self, path, method="GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read().decode("utf-8")
                return response.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(body)
            except json.JSONDecodeError:
                return exc.code, {"raw": body}


def compute_observation(provider, seat, node, *, free_vram, total_vram, observed_at, stale_after, facts=None):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-{uuid.uuid4()}",
        "idempotency_key": f"validate-local-compute/{provider}/{seat}/{uuid.uuid4().hex}",
        "identity": {
            "provider": provider,
            "account": node,
            "seat": seat,
            "observer": {"node": node, "harness": "ollama"},
        },
        "provenance": {"kind": "probe", "source": "local-compute-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(stale_after),
        "signal": {
            "type": "local_compute",
            "unit": "bytes",
            "window": None,
            "facts": facts
            if facts is not None
            else {
                "free_vram_bytes": free_vram,
                "total_vram_bytes": total_vram,
                "gpu_util": 10,
                "cpu_load": 0.5,
                "free_mem_bytes": 32 * GIB,
                "total_mem_bytes": 64 * GIB,
                "reset_at": None,
            },
        },
    }


def excluded_reasons(pick_body, seat):
    for item in pick_body.get("excluded", []):
        if item["identity"]["seat"] == seat:
            return item["reasons"]
    return None


def candidate_seats(pick_body):
    return [item["identity"]["seat"] for item in pick_body.get("candidates", [])]


def run_cases(client):
    run = uuid.uuid4().hex[:8]
    provider = f"local-validate-{run}"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    seats = {
        "roomy": ("node-a", 20 * GIB),  # fresh, headroom
        "tight": ("node-b", 4 * GIB),  # fresh, below requirement
        "gone": ("node-c", 22 * GIB),  # stopped reporting: stale
    }
    registered = []
    try:
        for seat, (node, _free) in seats.items():
            code, body = client.call(
                "/v1/seats",
                "PUT",
                {"provider": provider, "account": node, "seat": seat, "capabilities": {"features": ["local"]}},
            )
            if code in (200, 201):
                registered.append((seat, node))
            report(f"setup: register node-bound seat {provider}/{seat}@{node}", code in (200, 201), json.dumps(body))

        for seat, (node, free) in seats.items():
            if seat == "gone":
                observed, stale = now - timedelta(minutes=10), now - timedelta(minutes=1)
            else:
                observed, stale = now, now + timedelta(minutes=30)
            obs = compute_observation(
                provider, seat, node, free_vram=free, total_vram=24 * GIB, observed_at=observed, stale_after=stale
            )
            code, body = client.call("/v1/observations", "POST", obs)
            report(f"positive: local_compute observation for {seat}@{node} is journaled", code == 201, json.dumps(body))

        # AC1: derives a seat state and appears in /v1/status + /v1/availability.
        query = urllib.parse.urlencode({"provider": provider, "seat": "roomy", "account": "node-a"})
        code, body = client.call("/v1/availability?" + query)
        snapshot = body.get("snapshot", {}) if code == 200 else {}
        has_signal = any(s.get("type") == "local_compute" for s in snapshot.get("signals", []))
        report(
            "positive: /v1/availability derives `available` from fresh local_compute headroom",
            code == 200 and snapshot.get("state", {}).get("value") == "available" and has_signal,
            json.dumps(body),
        )
        code, body = client.call("/v1/status")
        status_seats = {
            item["identity"]["seat"]: item for item in body.get("seats", []) if item["identity"]["provider"] == provider
        }
        roomy = status_seats.get("roomy", {})
        report(
            "positive: /v1/status lists the local seat with its compute facts",
            code == 200
            and roomy.get("state") == "available"
            and (roomy.get("compute") or {}).get("facts", {}).get("free_vram_bytes") == 20 * GIB
            and (roomy.get("compute") or {}).get("fresh") is True,
            json.dumps(roomy),
        )
        tight = status_seats.get("tight", {})
        report(
            "negative: low free VRAM (4/24 GiB) derives `constrained`, not `available`",
            tight.get("state") == "constrained",
            json.dumps(tight),
        )

        # AC4: a node that stops reporting is stale/unknown, never available.
        gone = status_seats.get("gone", {})
        report(
            "negative: a node that stopped reporting derives `unknown` and is flagged stale",
            gone.get("state") == "unknown"
            and gone.get("freshness", {}).get("stale") is True
            and (gone.get("compute") or {}).get("fresh") is False,
            json.dumps(gone),
        )

        # AC2: pick with min_vram_bytes.
        pick = {"requirements": {"min_vram_bytes": 8 * GIB}, "constraints": {"providers": [provider]}}
        code, body = client.call("/v1/pick", "POST", pick)
        report(
            "positive: pick with min_vram_bytes=8GiB selects the node-bound seat with headroom",
            code == 200 and candidate_seats(body) == ["roomy"] and body["candidates"][0]["facts"].get("compute"),
            json.dumps(body),
        )
        report(
            "negative: pick excludes a node whose fresh signal shows less free VRAM",
            "free_vram_bytes_below_requirement" in (excluded_reasons(body, "tight") or []),
            json.dumps(body.get("excluded")),
        )
        report(
            "negative: pick excludes a node whose compute signal is stale (never assumed available)",
            "compute_signal_missing_or_stale" in (excluded_reasons(body, "gone") or []),
            json.dumps(body.get("excluded")),
        )

        # AC3: constraints.nodes + local_compute compose.
        pick_a = {
            "requirements": {"min_vram_bytes": 8 * GIB},
            "constraints": {"providers": [provider], "nodes": ["node-a"]},
        }
        code, body = client.call("/v1/pick", "POST", pick_a)
        report(
            "positive: constraints.nodes=[node-a] + min_vram_bytes selects the attested node with headroom",
            code == 200 and candidate_seats(body) == ["roomy"],
            json.dumps(body),
        )
        pick_bc = {
            "requirements": {"min_vram_bytes": 8 * GIB},
            "constraints": {"providers": [provider], "nodes": ["node-b", "node-c"]},
        }
        code, body = client.call("/v1/pick", "POST", pick_bc)
        roomy_reasons = excluded_reasons(body, "roomy") or []
        report(
            "negative: constraints.nodes excluding the headroom node leaves no eligible seat",
            code == 200
            and candidate_seats(body) == []
            and "topology_node_not_attested" in roomy_reasons
            and "compute_signal_missing_or_stale" in roomy_reasons,
            json.dumps(body),
        )

        # Contract negatives.
        bad = compute_observation(
            provider,
            "roomy",
            "node-a",
            free_vram=None,
            total_vram=None,
            observed_at=now,
            stale_after=now + timedelta(minutes=5),
            facts={"gpu_util": 5},
        )
        code, body = client.call("/v1/observations", "POST", bad)
        report("negative: local_compute missing required facts is rejected (422)", code == 422, json.dumps(body))
        code, body = client.call(
            "/v1/pick", "POST", {"requirements": {"min_vram_bytes": 0}, "constraints": {"providers": [provider]}}
        )
        report("negative: pick rejects non-positive min_vram_bytes (422)", code == 422, json.dumps(body))
    finally:
        for seat, node in registered:
            query = urllib.parse.urlencode({"account": node})
            client.call(f"/v1/seats/{provider}/{seat}?{query}", "DELETE")


def probe_cases():
    """The shipped probe emits schema-valid local_compute evidence with honest nulls."""
    from metewright.probes import LocalComputeProbe
    from metewright.validation import validate_observation

    with tempfile.TemporaryDirectory() as tmp:
        recorded = Path(tmp) / "compute.json"
        recorded.write_text(json.dumps({"free_vram_bytes": 10 * GIB, "total_vram_bytes": 24 * GIB, "cpu_load": 1.0}))
        options = {
            "provider": "local-ollama",
            "account": "node-a",
            "seat": "llama",
            "node": "node-a",
            "harness": "ollama",
            "local_compute_recorded_response": str(recorded),
            "min_free_vram_bytes": 12 * GIB,
        }
        result = LocalComputeProbe().collect(options)
        obs = result.observations[0] if result.observations else {}
        facts = obs.get("signal", {}).get("facts", {})
        report(
            "positive: local-compute-probe emits a schema-valid node-bound local_compute observation",
            result.status == "ok"
            and not validate_observation(obs)
            and obs["identity"]["observer"]["node"] == "node-a"
            and facts.get("free_vram_bytes") == 10 * GIB,
            json.dumps(obs),
        )
        from metewright.derive import local_compute_state

        report(
            "negative: free VRAM below the declared model floor derives `exhausted`",
            local_compute_state(facts) == "exhausted",
            json.dumps(facts),
        )
        report(
            "negative: unmeasured VRAM/memory (null facts) derives `unknown`, never free",
            facts.get("free_mem_bytes") is None
            and local_compute_state({"free_vram_bytes": None, "free_mem_bytes": None, "cpu_load": None}) == "unknown",
            json.dumps(facts),
        )
        live = LocalComputeProbe().discover({"node": None})
        report("negative: probe refuses a seat that is not bound to a node", live["available"] is False, str(live))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    return [sys.executable, "-m", "metewright.cli"]


def local_server():
    tmp = tempfile.mkdtemp(prefix="mw-local-compute-")
    config = Path(tmp) / "config.json"
    config.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}))
    port = free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    server = subprocess.Popen(
        [
            *cli_command(),
            "serve",
            "--db",
            str(Path(tmp) / "mw.db"),
            "--config",
            str(config),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    client = Client(base)
    for _ in range(100):
        if server.poll() is not None:
            break
        try:
            if client.call("/v1/status")[0] == 200:
                return server, client, tmp
        except OSError:
            pass
        time.sleep(0.1)
    server.terminate()
    raise RuntimeError("local metewright serve did not start: " + (server.stderr.read() if server.stderr else ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", help="deployed metewright base URL; default starts an ephemeral local server")
    args = parser.parse_args()
    probe_cases()
    if args.base:
        run_cases(Client(args.base, os.environ.get("METEWRIGHT_WRITE_TOKEN")))
    else:
        server, client, tmp = local_server()
        try:
            run_cases(client)
        finally:
            server.terminate()
            server.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'PASS' if not FAILURES else 'FAIL'} validate_local_compute: {FAILURES} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
