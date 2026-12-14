#!/usr/bin/env python3
"""Post-deploy validator for the web-editable config surface (GET/PUT /v1/config, GET /v1/probes).

Starts a real `metewright serve` against a temp config file and exercises:
positive — GET returns the raw document + metadata, PUT persists atomically,
  applies the new seat to the in-memory config, and leaves a .bak backup;
negative — an invalid schema, an unknown probe name, and a secret-like key are
  rejected 422 with the file untouched, and malformed JSON is a 400.

Run: python scripts/validate_config_api.py
"""

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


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


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            try:
                return resp.status, json.loads(resp.read().decode())
            except json.JSONDecodeError:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode())
        except json.JSONDecodeError:
            return exc.code, {}


def start_server(config_path, db_path):
    port = free_port()
    server = subprocess.Popen(
        [
            *cli_command(),
            "serve",
            "--db",
            str(db_path),
            "--config",
            str(config_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.poll() is not None:
            return server, base, False
        try:
            status, _ = request(base, "GET", "/")
            if status == 200:
                return server, base, True
        except OSError:
            time.sleep(0.1)
    return server, base, False


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix="metewright-config-api-") as temp:
        tmp = Path(temp)
        config_path = tmp / "config.json"
        base_config = {
            "schema_version": "metewright.config.v1",
            "seats": [
                {
                    "provider": "claude",
                    "account": "work",
                    "seat": "primary",
                    "probes": [{"name": "claude-code-usage-probe"}],
                }
            ],
        }
        config_path.write_text(json.dumps(base_config, indent=2) + "\n", encoding="utf-8")
        server, base, started = start_server(config_path, tmp / "srv.db")
        try:
            failures += not report("positive: config service starts", started)
            if not started:
                return 1

            status, doc = request(base, "GET", "/v1/config")
            failures += not report(
                "positive: GET /v1/config returns raw document + metadata",
                status == 200
                and doc.get("schema_version") == "metewright.config-document.v1"
                and doc.get("exists") is True
                and doc.get("writable") is True
                and doc.get("error") is None
                and doc.get("config", {}).get("seats") == base_config["seats"],
                f"{status} {doc.get('error')}",
            )

            status, probes = request(base, "GET", "/v1/probes")
            names = {p["name"] for p in probes.get("probes", [])}
            failures += not report(
                "positive: GET /v1/probes lists manifest probes with option keys",
                status == 200
                and "claude-code-usage-probe" in names
                and "timeout"
                in next(p["option_keys"] for p in probes["probes"] if p["name"] == "claude-code-usage-probe"),
                f"{status} {len(names)} probes",
            )

            new_config = dict(base_config)
            new_config["seats"] = base_config["seats"] + [
                {
                    "provider": "codex",
                    "seat": "default",
                    "probes": [{"name": "codex-appserver-probe", "options": {"timeout": 30}}],
                }
            ]
            status, result = request(base, "PUT", "/v1/config", new_config)
            on_disk = json.loads(config_path.read_text())
            backup = config_path.with_name("config.json.bak")
            failures += not report(
                "positive: PUT /v1/config persists atomically with .bak and applies",
                status == 200
                and result.get("status") == "applied"
                and result.get("seats") == 2
                and on_disk["seats"] == new_config["seats"]
                and backup.exists()
                and json.loads(backup.read_text())["seats"] == base_config["seats"],
                f"{status} {result}",
            )
            status, fresh = request(base, "GET", "/v1/config")
            failures += not report(
                "positive: post-PUT GET serves the new document",
                status == 200 and len(fresh.get("config", {}).get("seats", [])) == 2,
                f"{status}",
            )

            status, err = request(base, "PUT", "/v1/config", {"schema_version": "bogus", "seats": []})
            failures += not report(
                "negative: PUT rejects wrong schema_version, file untouched",
                status == 422
                and err.get("error") == "invalid_config"
                and len(json.loads(config_path.read_text())["seats"]) == 2,
                f"{status} {err}",
            )

            bad_probe = dict(new_config)
            bad_probe["seats"] = [{"provider": "x", "seat": "s", "probes": [{"name": "not-a-probe"}]}]
            status, err = request(base, "PUT", "/v1/config", bad_probe)
            failures += not report(
                "negative: PUT rejects an unknown probe name",
                status == 422 and "probes[0].name" in (err.get("details") or [""])[0],
                f"{status} {err}",
            )

            bad_secret = dict(new_config)
            bad_secret["ship"] = {"endpoint": "https://sink", "token": "abc"}
            status, err = request(base, "PUT", "/v1/config", bad_secret)
            failures += not report(
                "negative: PUT rejects a secret-like key",
                status == 422 and "secret" in (err.get("details") or [""])[0].lower(),
                f"{status} {err}",
            )

            req = urllib.request.Request(
                base + "/v1/config",
                data=b"{not json",
                headers={"Content-Type": "application/json"},
                method="PUT",
            )
            try:
                urllib.request.urlopen(req, timeout=10)
                malformed_status = 200
            except urllib.error.HTTPError as exc:
                malformed_status = exc.code
            failures += not report(
                "negative: PUT rejects malformed JSON",
                malformed_status == 400,
                f"status {malformed_status}",
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
    if failures:
        print(f"FAIL: {failures} config-api validation case(s) failed")
        return 1
    print("PASS: all config-api validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
