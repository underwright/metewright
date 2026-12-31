#!/usr/bin/env python3
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    raise RuntimeError("metewright console script is not installed")


def run_cli(*args, input_text=None, timeout=15):
    return subprocess.run(
        [*cli_command(), *args],
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def read_json(url):
    with urllib.request.urlopen(url, timeout=2) as response:
        return json.loads(response.read().decode("utf-8"))


def post_json(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    failures = 0
    valid_fixture = json.loads(
        (ROOT / "examples" / "observations" / "valid-quota-usage.json").read_text(encoding="utf-8")
    )
    invalid_fixture = json.loads(
        (ROOT / "examples" / "observations" / "invalid-missing-provenance.json").read_text(encoding="utf-8")
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db = tmp_path / "metewright.db"

        empty_config = tmp_path / "empty-config.json"
        empty_config.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}), encoding="utf-8")
        empty = run_cli("status", "--db", str(db), "--config", str(empty_config))
        empty_ok = empty.returncode == 0
        empty_detail = ""
        if empty_ok:
            try:
                status = json.loads(empty.stdout)
                empty_ok = (
                    status["schema_version"] == "metewright.status.v1"
                    and status["fleet"]["observation_count"] == 0
                    and status["seats"] == []
                )
            except (KeyError, json.JSONDecodeError) as exc:
                empty_ok = False
                empty_detail = str(exc)
        failures += not report(
            "positive: metewright status returns empty-fleet state", empty_ok, empty_detail or empty.stderr
        )

        observations = []
        for index in range(3):
            observation = json.loads(json.dumps(valid_fixture))
            observation["observation_id"] = f"obs-service-scaffold-{index}"
            observation["idempotency_key"] = f"service-scaffold/{index}"
            observations.append(observation)

        ingest_results = []
        for index, observation in enumerate(observations):
            path = tmp_path / f"observation-{index}.json"
            path.write_text(json.dumps(observation), encoding="utf-8")
            ingest_results.append(run_cli("ingest", "--db", str(db), str(path)))
        ingest_ok = all(result.returncode == 0 for result in ingest_results)
        if ingest_ok:
            payloads = [json.loads(result.stdout) for result in ingest_results]
            ingest_ok = [payload["sequence"] for payload in payloads] == [1, 2, 3] and all(
                payload["status"] == "ingested" for payload in payloads
            )
        failures += not report(
            "positive: metewright ingest appends three valid observations",
            ingest_ok,
            "; ".join(result.stderr for result in ingest_results if result.stderr),
        )

        schema_names = [
            "observation.schema.json",
            "model-catalog-import.schema.json",
            "model-catalog-override.schema.json",
        ]
        schemas_match = all(
            (ROOT / "metewright" / "schemas" / name).read_text(encoding="utf-8")
            == (ROOT / "schemas" / name).read_text(encoding="utf-8")
            for name in schema_names
        )
        failures += not report(
            "positive: packaged observation/model-catalog schemas match canonical schemas", schemas_match
        )

        duplicate = run_cli("ingest", "--db", str(db), str(tmp_path / "observation-0.json"))
        duplicate_ok = duplicate.returncode == 0 and json.loads(duplicate.stdout)["status"] == "duplicate"
        failures += not report(
            "positive: idempotent retry does not duplicate an observation", duplicate_ok, duplicate.stderr
        )

        journal = run_cli("journal", "--db", str(db))
        journal_ok = journal.returncode == 0
        if journal_ok:
            entries = json.loads(journal.stdout)
            journal_ok = [entry["sequence"] for entry in entries] == [1, 2, 3] and [
                entry["observation"]["observation_id"] for entry in entries
            ] == [observation["observation_id"] for observation in observations]
        failures += not report("positive: journal reads observations back in append order", journal_ok, journal.stderr)

        conflict_observation = json.loads(json.dumps(observations[0]))
        conflict_observation["observation_id"] = "obs-service-scaffold-conflict"
        conflict_observation["observed_at"] = "2026-11-30T05:59:00Z"
        conflict_path = tmp_path / "conflicting-observation.json"
        conflict_path.write_text(json.dumps(conflict_observation), encoding="utf-8")
        conflict = run_cli("ingest", "--db", str(db), str(conflict_path))
        conflict_count = sqlite3.connect(db).execute("SELECT COUNT(*) FROM metewright_observations").fetchone()[0]
        failures += not report(
            "negative: reused idempotency key with different payload is rejected",
            conflict.returncode != 0 and "idempotency" in conflict.stderr and conflict_count == 3,
            conflict.stderr,
        )

        invalid_path = tmp_path / "invalid-observation.json"
        invalid_path.write_text(json.dumps(invalid_fixture), encoding="utf-8")
        invalid = run_cli("ingest", "--db", str(db), str(invalid_path))
        failures += not report(
            "negative: invalid observation is rejected before persistence",
            invalid.returncode != 0 and "FAIL" in invalid.stderr,
            invalid.stderr,
        )

        append_only_ok = False
        connection = sqlite3.connect(db)
        try:
            try:
                connection.execute("UPDATE metewright_observations SET seat = 'changed' WHERE sequence = 1")
                update_rejected = False
            except sqlite3.DatabaseError:
                update_rejected = True
            try:
                connection.execute("DELETE FROM metewright_observations WHERE sequence = 1")
                delete_rejected = False
            except sqlite3.DatabaseError:
                delete_rejected = True
            remaining = connection.execute("SELECT COUNT(*) FROM metewright_observations").fetchone()[0]
            append_only_ok = update_rejected and delete_rejected and remaining == 3
        finally:
            connection.close()
        failures += not report("negative: SQLite journal rejects update and delete", append_only_ok)

        configured = run_cli(
            "status",
            "--db",
            str(tmp_path / "configured.db"),
            "--config",
            str(ROOT / "examples" / "config" / "basic.json"),
        )
        configured_ok = configured.returncode == 0
        if configured_ok:
            configured_status = json.loads(configured.stdout)
            configured_ok = (
                configured_status["fleet"]["configured_seat_count"] == 1 and len(configured_status["seats"]) == 1
            )
        failures += not report("positive: config declares a seat without credentials", configured_ok, configured.stderr)

        bad_config = run_cli(
            "status",
            "--db",
            str(tmp_path / "bad-config.db"),
            "--config",
            str(ROOT / "examples" / "config" / "invalid-secret-key.json"),
        )
        failures += not report(
            "negative: config containing secret-like key is rejected",
            bad_config.returncode != 0 and "secret-like" in bad_config.stderr,
            bad_config.stderr,
        )

        port = free_port()
        server = subprocess.Popen(
            [*cli_command(), "serve", "--db", str(tmp_path / "server.db"), "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        serve_ok = False
        http_positive_ok = False
        http_negative_ok = False
        http_conflict_ok = False
        serve_detail = ""
        try:
            for _ in range(50):
                if server.poll() is not None:
                    break
                try:
                    served_status = read_json(f"http://127.0.0.1:{port}/v1/status")
                    serve_ok = served_status["schema_version"] == "metewright.status.v1"
                    break
                except (OSError, KeyError, json.JSONDecodeError):
                    time.sleep(0.1)
            if serve_ok:
                http_observation = json.loads(json.dumps(valid_fixture))
                http_observation["observation_id"] = "obs-service-scaffold-http"
                http_observation["idempotency_key"] = "service-scaffold/http"
                code, body = post_json(f"http://127.0.0.1:{port}/v1/observations", http_observation)
                http_positive_ok = code == 201 and body["status"] == "ingested"

                http_conflict = json.loads(json.dumps(http_observation))
                http_conflict["observation_id"] = "obs-service-scaffold-http-conflict"
                code, body = post_json(f"http://127.0.0.1:{port}/v1/observations", http_conflict)
                http_conflict_ok = code == 409 and body["error"] == "idempotency_conflict"

                code, body = post_json(f"http://127.0.0.1:{port}/v1/observations", invalid_fixture)
                http_negative_ok = code == 422 and body["error"] == "invalid_observation"
        finally:
            server.terminate()
            try:
                _, stderr = server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                _, stderr = server.communicate(timeout=5)
            serve_detail = stderr.strip()
        failures += not report("positive: metewright serve starts and serves status", serve_ok, serve_detail)
        failures += not report("positive: HTTP ingest accepts a valid observation", http_positive_ok)
        failures += not report("negative: HTTP ingest rejects invalid observation", http_negative_ok)
        failures += not report("negative: HTTP ingest rejects idempotency conflicts", http_conflict_ok)

    if failures:
        print(f"FAIL: {failures} service scaffold validation case(s) failed")
        return 1
    print("PASS: all service scaffold validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
