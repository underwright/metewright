#!/usr/bin/env python3
"""Seat registry write-API validator (gh-111).

Requirements: the metewright package installed in the running interpreter (``pip install -e .``);
no network beyond 127.0.0.1. Fixtures: a temp dir holding config.json + SQLite store, created and
removed by this script. Two `metewright serve` processes are started (the second proves restart
survival) with read/write bearer tokens configured via env.

Positive cases
  * PUT /v1/seats registers a store-only seat -> appears in /v1/status, accepts observations
  * PUT again with new capabilities -> 200 updated, reflected in /v1/seats/registry and /v1/pick
  * DELETE /v1/seats/{provider}/{seat} -> seat gone from /v1/status, availability 410,
    but `metewright history` still returns its journal rows
  * DELETE of a config.json seat soft-disables it; re-PUT re-activates it
  * POST /v1/observations/annotate attaches a note readable via /v1/observations/annotations
  * restart: API-registered/disabled state survives a fresh `serve` against the same store;
    config.json seats are still the boot source
Negative cases
  * malformed PUT (missing seat, bad capabilities, secret-like key, unknown field) -> 400
  * write with the read token -> 403; write with no token -> 401
  * hard delete of a seat with journal history -> 409
  * DELETE /v1/observations/{id} -> 405 (journal is append-only)
  * annotate an unknown observation -> 404

Prints PASS/FAIL per case; exits 1 on any failure.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

WRITE_TOKEN = "seat-crud-write-token-0001"
READ_TOKEN = "seat-crud-read-token-0001"
RESULTS = []


def report(name, ok, detail=""):
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + str(detail) if detail and not ok else ''}", flush=True)
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    if exe.is_file():
        return [str(exe)]
    if shutil.which("metewright"):
        return ["metewright"]
    # No console script installed: run the package from this checkout.
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(base, method, path, payload=None, token=WRITE_TOKEN):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def observation(provider, account, seat, suffix, used=10):
    now = datetime.now(timezone.utc)
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-seat-crud-{suffix}",
        "idempotency_key": f"seat-crud/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "validator", "harness": "seat-crud"},
        },
        "provenance": {"kind": "probe", "source": "seat-crud-validator"},
        "observed_at": iso(now - timedelta(minutes=1)),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": 100, "reset_at": iso(now + timedelta(hours=4))},
        },
    }


def status_keys(base):
    code, body = call(base, "GET", "/v1/status", token=READ_TOKEN)
    if code != 200:
        return set()
    return {(s["identity"]["provider"], s["identity"]["account"], s["identity"]["seat"]) for s in body["seats"]}


class Server:
    def __init__(self, config_path, db_path, env):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.process = subprocess.Popen(
            [*cli(), "serve", "--config", str(config_path), "--db", str(db_path), "--port", str(self.port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"serve exited early: {self.process.communicate()[1]}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("serve did not start listening")

    def stop(self):
        self.process.terminate()
        try:
            self.process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()


def history_rows(env, db_path, provider, account, seat):
    result = subprocess.run(
        [*cli(), "history", "--db", str(db_path), "--provider", provider, "--account", account, "--seat", seat],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return -1
    return json.loads(result.stdout)["count"]


def main() -> int:
    temp = Path(tempfile.mkdtemp(prefix="metewright-seat-crud-"))
    config_path = temp / "config.json"
    db_path = temp / "metewright.db"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "service": {"auth": {"write_env": "MW_SEAT_CRUD_WRITE", "read_env": "MW_SEAT_CRUD_READ"}},
                "seats": [{"provider": "boot", "account": "cfg", "seat": "one"}],
            }
        )
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    pythonpath = os.pathsep.join(p for p in (repo_root, os.environ.get("PYTHONPATH", "")) if p)
    env = {**os.environ, "PYTHONPATH": pythonpath, "MW_SEAT_CRUD_WRITE": WRITE_TOKEN, "MW_SEAT_CRUD_READ": READ_TOKEN}
    new_key = ("apiprov", "team", "s1")
    server = Server(config_path, db_path, env)
    try:
        base = server.base
        # --- create -------------------------------------------------------------------------
        seat_doc = {
            "provider": "apiprov",
            "account": "team",
            "seat": "s1",
            "plan": "max",
            "capabilities": {"model_tier": "light", "context_tokens": 100000},
            "metadata": {"owner": "ops"},
        }
        code, body = call(base, "PUT", "/v1/seats", seat_doc)
        report("positive: PUT /v1/seats creates a seat (201)", code == 201 and body.get("status") == "created", body)
        report("positive: created seat appears in /v1/status", new_key in status_keys(base))
        code, body = call(base, "POST", "/v1/observations", observation(*new_key, "a"))
        report("positive: created seat accepts observations", code == 201, f"{code} {body}")
        code, body = call(base, "GET", "/v1/status", token=READ_TOKEN)
        seat_row = next((s for s in body.get("seats", []) if s["identity"]["seat"] == "s1"), {})
        report("positive: status derives the new seat's state", seat_row.get("observation_count") == 1, seat_row)

        # --- update -------------------------------------------------------------------------
        code, body = call(base, "POST", "/v1/seats", {**seat_doc, "capabilities": {"model_tier": "heavy"}})
        report("positive: re-PUT updates the seat (200)", code == 200 and body.get("status") == "updated", body)
        _, registry = call(base, "GET", "/v1/seats/registry", token=READ_TOKEN)
        reg = next((r for r in registry.get("seats", []) if r["seat"] == "s1"), {})
        report(
            "positive: updated capabilities reflected in /v1/seats/registry",
            reg.get("document", {}).get("capabilities") == {"model_tier": "heavy"} and reg.get("status") == "active",
            reg,
        )
        code, pick = call(
            base,
            "POST",
            "/v1/pick",
            {"requirements": {"model_tier": "heavy"}, "constraints": {"providers": ["apiprov"]}},
            token=READ_TOKEN,
        )
        excluded = [e for e in pick.get("excluded", []) if e["identity"]["seat"] == "s1"]
        report("positive: /v1/pick sees the updated capabilities", code == 200 and not excluded, json.dumps(pick)[:400])

        # --- negatives: validation + auth -----------------------------------------------------
        cases = {
            "missing seat": {"provider": "apiprov"},
            "missing provider": {"seat": "x"},
            "malformed capabilities": {"provider": "p", "seat": "x", "capabilities": {"model_tier": "giant"}},
            "capabilities not an object": {"provider": "p", "seat": "x", "capabilities": ["heavy"]},
            "secret-like key": {"provider": "p", "seat": "x", "metadata": {"api_key": "nope"}},
            "unknown field": {"provider": "p", "seat": "x", "probes": []},
        }
        for label, doc in cases.items():
            code, body = call(base, "PUT", "/v1/seats", doc)
            report(
                f"negative: malformed PUT ({label}) -> 400 with error body",
                code == 400 and body.get("error") == "invalid_seat" and body.get("details"),
                f"{code} {body}",
            )
        code, body = call(base, "PUT", "/v1/seats", {"provider": "evil", "seat": "x"}, token=READ_TOKEN)
        report("negative: write with read token -> 403", code == 403, f"{code} {body}")
        code, body = call(base, "PUT", "/v1/seats", {"provider": "evil", "seat": "x"}, token=None)
        report("negative: write without token -> 401", code == 401, f"{code} {body}")
        code, body = call(base, "DELETE", "/v1/seats/apiprov/s1?account=team", token=READ_TOKEN)
        report("negative: DELETE with read token -> 403", code == 403, f"{code} {body}")
        _, registry = call(base, "GET", "/v1/seats/registry", token=READ_TOKEN)
        report(
            "negative: denied/invalid writes left no registry rows",
            {r["provider"] for r in registry.get("seats", [])} == {"apiprov"},
            registry,
        )

        # --- annotate ---------------------------------------------------------------------------
        code, body = call(
            base,
            "POST",
            "/v1/observations/annotate",
            {"observation_id": "obs-seat-crud-a", "note": "seat-auth manually renewed here", "author": "ops"},
        )
        report("positive: annotate an observation (201)", code == 201, f"{code} {body}")
        code, body = call(base, "GET", "/v1/observations/annotations?observation_id=obs-seat-crud-a", token=READ_TOKEN)
        report(
            "positive: annotation readable",
            code == 200 and body.get("count") == 1 and body["annotations"][0]["note"].startswith("seat-auth"),
            body,
        )
        code, body = call(base, "POST", "/v1/observations/annotate", {"observation_id": "nope", "note": "x"})
        report("negative: annotate unknown observation -> 404", code == 404, f"{code} {body}")
        code, body = call(base, "DELETE", "/v1/observations/obs-seat-crud-a")
        report("negative: DELETE /v1/observations/{id} -> 405 append-only", code == 405, f"{code} {body}")

        # --- disable ----------------------------------------------------------------------------
        code, body = call(base, "DELETE", "/v1/seats/apiprov/s1?account=team&hard=true")
        report("negative: hard delete of a seat with history -> 409", code == 409, f"{code} {body}")
        code, body = call(base, "DELETE", "/v1/seats/apiprov/s1?account=team")
        report("positive: DELETE soft-disables the seat", code == 200 and body.get("status") == "disabled", body)
        report("positive: disabled seat gone from /v1/status", new_key not in status_keys(base))
        code, body = call(base, "GET", "/v1/availability?provider=apiprov&account=team&seat=s1", token=READ_TOKEN)
        report("positive: disabled seat stops state-reporting (availability 410)", code == 410, f"{code} {body}")
        report(
            "positive: disabled seat history still queryable (metewright history)",
            history_rows(env, db_path, *new_key) == 1,
        )
        code, body = call(base, "DELETE", "/v1/seats/boot/one?account=cfg")
        report("positive: config.json seat can be soft-disabled", code == 200, f"{code} {body}")
        report("positive: disabled config seat hidden from status", ("boot", "cfg", "one") not in status_keys(base))
        code, body = call(base, "DELETE", "/v1/seats/ghost/none")
        report("negative: DELETE unknown seat -> 404", code == 404, f"{code} {body}")
    finally:
        server.stop()

    # --- restart: store-backed registry survives, config.json is still the boot source ----------
    server = Server(config_path, db_path, env)
    try:
        base = server.base
        _, registry = call(base, "GET", "/v1/seats/registry", token=READ_TOKEN)
        statuses = {(r["provider"], r["account"], r["seat"]): r["status"] for r in registry.get("seats", [])}
        report(
            "positive: registry state survives restart",
            statuses.get(new_key) == "disabled" and statuses.get(("boot", "cfg", "one")) == "disabled",
            statuses,
        )
        code, body = call(base, "PUT", "/v1/seats", {"provider": "boot", "account": "cfg", "seat": "one"})
        report("positive: re-PUT re-activates a disabled seat", code == 200 and body["seat"]["status"] == "active")
        code, body = call(base, "PUT", "/v1/seats", {"provider": "apiprov2", "seat": "s2"})
        report("positive: seat created after restart (201)", code == 201, f"{code} {body}")
        keys = status_keys(base)
        report(
            "positive: after restart status = config seats + active registry seats, minus disabled",
            ("boot", "cfg", "one") in keys and ("apiprov2", None, "s2") in keys and new_key not in keys,
            sorted(map(str, keys)),
        )
    finally:
        server.stop()
        shutil.rmtree(temp, ignore_errors=True)

    failed = RESULTS.count(False)
    print(f"{'PASS' if not failed else 'FAIL'}: {len(RESULTS) - failed}/{len(RESULTS)} seat CRUD cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
