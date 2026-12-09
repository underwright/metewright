#!/usr/bin/env python3
import json
import os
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
WRITE_ENV = "METEWRIGHT_WRITE_TOKEN"
READ_ENV = "METEWRIGHT_READ_TOKEN"
WRITE_VALUE = "write-validation-credential"
READ_VALUE = "read-validation-credential"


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


def clean_env(with_auth=False):
    env = os.environ.copy()
    env.pop(WRITE_ENV, None)
    env.pop(READ_ENV, None)
    if with_auth:
        env[WRITE_ENV] = WRITE_VALUE
        env[READ_ENV] = READ_VALUE
    return env


def run_cli(*args, env=None, timeout=10):
    return subprocess.run(
        [*cli_command(), *args],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def start_cli(*args, env):
    return subprocess.Popen(
        [*cli_command(), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def expect_quick_failure(name, args, env, expected):
    process = start_cli(*args, env=env)
    try:
        _, stderr = process.communicate(timeout=3)
        ok = process.returncode != 0 and expected in stderr
        detail = stderr.strip()
    except subprocess.TimeoutExpired:
        process.kill()
        _, stderr = process.communicate(timeout=3)
        ok = False
        detail = "process did not exit; " + stderr.strip()
    return report(name, ok, detail)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def synthetic_canaries():
    return {
        "@@BEARER@@": "bearer-" + "Aa1" * 12,
        "@@API_KEY@@": "sk-ant-oat01-" + "Ab1" * 8,
        "@@COOKIE@@": "cookie-" + "C3d" * 10,
        "@@JWT@@": "eyJ" + "A1b" * 12 + "." + "eyJ" + "C2d" * 12 + "." + "S3f" * 14,
        "@@GITHUB_TOKEN@@": "ghp_" + "A1b" * 12,
        "@@PASSWORD@@": "password-" + "D4e" * 10,
        "@@SLACK_TOKEN@@": "xoxb-" + "123456789012" + "-" + "abcdefghijkl",
        "@@AWS_KEY@@": "AKIA" + "ABCDEFGHIJKLMNOP",
        "@@URL_PASSWORD@@": "url-password-" + "E5f" * 8,
        "@@GOOGLE_KEY@@": "AIza" + "D4iE2wzV1Kk8m0abcxyz",
    }


def redaction_observation():
    fixture = json.loads((ROOT / "examples" / "security" / "redaction-observation.json").read_text(encoding="utf-8"))
    canaries = synthetic_canaries()

    def substitute(value):
        if isinstance(value, str):
            for placeholder, secret in canaries.items():
                value = value.replace(placeholder, secret)
            return value
        if isinstance(value, list):
            return [substitute(child) for child in value]
        if isinstance(value, dict):
            return {key: substitute(child) for key, child in value.items()}
        return value

    observation = substitute(fixture)
    observation["signal"]["facts"]["nested"]["rsaPrivateKey"] = (
        "-----BEGIN TEST PRIVATE KEY-----\nnot-a-real-private-key\n-----END TEST PRIVATE KEY-----"
    )
    aws_secret = "AwsSecret" + "F6g" * 8
    observation["signal"]["facts"]["nested"]["aws_secret_access_key"] = aws_secret
    canary_values = list(canaries.values()) + [observation["signal"]["facts"]["nested"]["rsaPrivateKey"], aws_secret]
    return observation, canary_values


def scan_clean(name, text, canaries, require_redaction=True):
    leaked = [canary[:18] for canary in canaries if canary and canary in text]
    ok = not leaked and (not require_redaction or "[REDACTED]" in text)
    detail = "leaked canaries: " + ", ".join(leaked) if leaked else ""
    return report(name, ok, detail)


def main():
    failures = 0
    doc_path = ROOT / "docs" / "security-privacy-baseline.md"
    doc = doc_path.read_text(encoding="utf-8") if doc_path.is_file() else ""
    doc_ok = all(
        phrase in doc
        for phrase in [
            "Threat model",
            "127.0.0.1",
            "Authorization: Bearer",
            "tls_terminating_proxy",
            "[REDACTED]",
            "retention.max_observation_age_days",
            "not a credential",
        ]
    )
    failures += not report(
        "positive: security baseline documents threat model, auth, transport, redaction, retention", doc_ok
    )

    remote_config = json.loads((ROOT / "examples" / "config" / "remote.json").read_text(encoding="utf-8"))
    config_positive = run_cli(
        "status",
        "--db",
        ":memory:",
        "--config",
        str(ROOT / "examples" / "config" / "remote.json"),
        env=clean_env(True),
    )
    failures += not report(
        "positive: remote config uses env-var credential references, not stored secrets",
        config_positive.returncode == 0,
        config_positive.stderr,
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        failures += not expect_quick_failure(
            "negative: non-loopback bind is refused under secure default configuration",
            ["serve", "--db", str(tmp_path / "default-remote.db"), "--host", "0.0.0.0", "--port", str(free_port())],
            clean_env(False),
            "secure default",
        )

        remote_path = tmp_path / "remote.json"
        remote_path.write_text(json.dumps(remote_config), encoding="utf-8")
        failures += not expect_quick_failure(
            "negative: remote mode refuses startup when write credential env var is absent",
            [
                "serve",
                "--db",
                str(tmp_path / "missing-auth.db"),
                "--config",
                str(remote_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(free_port()),
            ],
            clean_env(False),
            "environment variable",
        )

        insecure_remote = json.loads(json.dumps(remote_config))
        insecure_remote["service"]["tls_terminating_proxy"] = False
        insecure_path = tmp_path / "insecure-remote.json"
        insecure_path.write_text(json.dumps(insecure_remote), encoding="utf-8")
        insecure = run_cli("status", "--db", ":memory:", "--config", str(insecure_path), env=clean_env(True))
        failures += not report(
            "negative: remote config without TLS termination declaration is rejected",
            insecure.returncode != 0 and "tls_terminating_proxy" in insecure.stderr,
            insecure.stderr,
        )

        observation, canaries = redaction_observation()
        fixture_path = tmp_path / "redaction-input.json"
        fixture_path.write_text(json.dumps(observation), encoding="utf-8")
        redaction_db = tmp_path / "redaction.db"
        ingest = run_cli("ingest", "--db", str(redaction_db), str(fixture_path), env=clean_env(False))
        failures += not report(
            "positive: operator CLI write ingests a valid secret-bearing fixture after sanitization",
            ingest.returncode == 0 and json.loads(ingest.stdout)["status"] == "ingested",
            ingest.stderr,
        )
        raw_payload = sqlite3.connect(redaction_db).execute("SELECT payload FROM metewright_observations").fetchone()[0]
        failures += not scan_clean(
            "negative: token, cookie, API key, JWT, password, URL credential, and key canaries are not persisted",
            raw_payload,
            canaries,
        )
        journal = run_cli("journal", "--db", str(redaction_db), env=clean_env(False))
        failures += not scan_clean(
            "negative: exported journal output contains redactions but no secret canaries",
            journal.stdout + journal.stderr,
            canaries,
        )

        port = free_port()
        server_db = tmp_path / "auth-server.db"
        server = start_cli(
            "serve",
            "--db",
            str(server_db),
            "--config",
            str(remote_path),
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
            env=clean_env(True),
        )
        server_ok = False
        unauth_write = (0, {})
        invalid_write = (0, {})
        read_write = (0, {})
        authorized_write = (0, {})
        read_status = (0, {})
        write_status = (0, {})
        unauth_lease_pick = (0, {})
        read_lease_pick = (0, {})
        write_lease_pick = (0, {})
        read_plain_pick = (0, {})
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(50):
                if server.poll() is not None:
                    break
                try:
                    write_status = request_json(base + "/v1/status", token=WRITE_VALUE)
                    server_ok = write_status[0] == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            if server_ok:
                http_observation, http_canaries = redaction_observation()
                http_observation["observation_id"] = "obs-security-http-redaction"
                http_observation["idempotency_key"] = "security/http-redaction"
                unauth_write = request_json(base + "/v1/observations", "POST", http_observation)
                invalid_write = request_json(base + "/v1/observations", "POST", http_observation, "wrong-credential")
                read_write = request_json(base + "/v1/observations", "POST", http_observation, READ_VALUE)
                authorized_write = request_json(base + "/v1/observations", "POST", http_observation, WRITE_VALUE)
                read_status = request_json(base + "/v1/status", token=READ_VALUE)
                lease_pick = {
                    "requirements": {},
                    "estimated_cost": {"unit": "requests", "amount": 1},
                    "lease": {"ttl_seconds": 60, "harness": "security-validation"},
                }
                unauth_lease_pick = request_json(base + "/v1/pick", "POST", lease_pick)
                read_lease_pick = request_json(base + "/v1/pick", "POST", lease_pick, READ_VALUE)
                write_lease_pick = request_json(base + "/v1/pick", "POST", lease_pick, WRITE_VALUE)
                read_plain_pick = request_json(base + "/v1/pick", "POST", {"requirements": {}}, READ_VALUE)
                canaries.extend(http_canaries)
        finally:
            server.terminate()
            try:
                server_stdout, server_stderr = server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server_stdout, server_stderr = server.communicate(timeout=5)

        failures += not report("positive: authenticated service starts in explicit remote mode", server_ok)
        failures += not report(
            "negative: unauthenticated non-local-mode write is rejected",
            unauth_write[0] == 401,
            str(unauth_write),
        )
        failures += not report(
            "negative: incorrect bearer credential cannot write", invalid_write[0] == 401, str(invalid_write)
        )
        failures += not report(
            "negative: read-only credential is forbidden from writing",
            read_write[0] == 403 and read_write[1].get("error") == "write_forbidden",
            str(read_write),
        )
        failures += not report(
            "positive: authorized operator write path works",
            authorized_write[0] == 201 and authorized_write[1].get("status") == "ingested",
            str(authorized_write),
        )
        failures += not report(
            "positive: read-only credential can read fleet status",
            read_status[0] == 200 and read_status[1].get("schema_version") == "metewright.status.v1",
            str(read_status),
        )
        failures += not report(
            "negative: lease-requested pick requires authentication because it mutates allocation state",
            unauth_lease_pick[0] == 401,
            str(unauth_lease_pick),
        )
        failures += not report(
            "negative: read-only credential cannot issue a lease",
            read_lease_pick[0] == 403 and read_lease_pick[1].get("error") == "write_forbidden",
            str(read_lease_pick),
        )
        failures += not report(
            "positive: write credential may attempt a lease-requested pick",
            write_lease_pick[0] == 200 and "lease" in write_lease_pick[1],
            str(write_lease_pick),
        )
        failures += not report(
            "positive: read-only credential may still use non-mutating advisory pick",
            read_plain_pick[0] == 200 and "lease" not in read_plain_pick[1],
            str(read_plain_pick),
        )
        if server_db.is_file():
            rows = sqlite3.connect(server_db).execute("SELECT payload FROM metewright_observations").fetchall()
            server_payload = "".join(row[0] for row in rows)
            failures += not scan_clean(
                "negative: HTTP-ingested observation persists no secret canaries", server_payload, canaries
            )
        failures += not scan_clean(
            "negative: service output and logs contain neither secret canaries nor bearer credentials",
            server_stdout + server_stderr,
            [*canaries, WRITE_VALUE, READ_VALUE],
            require_redaction=False,
        )

    if failures:
        print(f"FAIL: {failures} security validation case(s) failed")
        return 1
    print("PASS: all security validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
