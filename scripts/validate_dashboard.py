#!/usr/bin/env python3
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.dashboard import render_dashboard  # noqa: E402
from metewright.store import ObservationStore  # noqa: E402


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


def request(url, method="GET", payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as response:
            body = response.read().decode("utf-8")
            return response.status, body, dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def request_json(url, method="GET", payload=None, token=None):
    status, body, headers = request(url, method, payload, token)
    try:
        return status, json.loads(body), headers
    except json.JSONDecodeError:
        return status, {}, headers


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def quota_observation(seat, observed_at, stale_after, used, limit, reset_at, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-dashboard-validation-{suffix}",
        "idempotency_key": f"dashboard-validation/{seat}/{suffix}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": seat,
            "observer": {"node": "node-a", "harness": "dashboard-fixture"},
        },
        "provenance": {"kind": "probe", "source": "dashboard-validation-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(stale_after),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def manual_observation(seat, state, reset_at, observed_at):
    unique = uuid.uuid4().hex
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-dashboard-" + unique,
        "idempotency_key": f"dashboard-manual/claude/work/{seat}/{unique}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": seat,
            "observer": {"node": None, "harness": None},
        },
        "provenance": {"kind": "manual", "source": "operator-dashboard"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=1)),
        "signal": {
            "type": "seat_state",
            "unit": None,
            "window": None,
            "facts": {"state": state, "reset_at": reset_at, "reason": "manual dashboard attestation"},
        },
    }


def start_server(config_path, db_path, env=None):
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
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        if server.poll() is not None:
            return server, base, False
        try:
            status, _body, _headers = request(base + "/")
            if status == 200:
                return server, base, True
        except OSError:
            time.sleep(0.1)
    return server, base, False


def stop_server(server):
    server.terminate()
    try:
        return server.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        server.kill()
        return server.communicate(timeout=5)


def write_fixture_config(path):
    seats = ["primary", "secondary", "tertiary", "stale-seat", "empty-seat"]
    config = {
        "schema_version": "metewright.config.v1",
        "seats": [
            {
                "provider": "claude",
                "account": "work",
                "seat": seat,
                "capabilities": {"context_tokens": 200000, "model_tier": "heavy", "features": ["tools"]},
            }
            for seat in seats
        ],
    }
    path.write_text(json.dumps(config), encoding="utf-8")


def validate_html_escaping():
    now = datetime.now(timezone.utc)
    malicious = '<script>alert("xss")</script>'
    store = ObservationStore(":memory:")
    try:
        config = {
            "schema_version": "metewright.config.v1",
            "seats": [{"provider": "claude", "account": "work", "seat": malicious}],
        }
        rendered = render_dashboard(store, config, now, include_data=True)
    finally:
        store.close()
    return report(
        "negative: server-rendered dashboard escapes operator-controlled seat labels",
        malicious not in rendered and "&lt;script&gt;" in rendered,
        malicious if malicious in rendered else "",
    )


def validate_dashboard_http(config_path, db_path):
    failures = 0
    server, base, started = start_server(config_path, db_path)
    try:
        failures += not report("positive: dashboard service starts", started)
        if not started:
            return failures + 1
        now = datetime.now(timezone.utc).replace(microsecond=0)
        reset_at = now + timedelta(hours=5)
        observations = []
        for index, (minutes, used) in enumerate([(60, 20.0), (30, 35.0), (0, 50.0)], start=1):
            observed = now - timedelta(minutes=minutes)
            observations.append(
                quota_observation(
                    "primary", observed, now + timedelta(hours=1), used, 100.0, reset_at, f"primary-{index}"
                )
            )
        observations.extend(
            [
                quota_observation(
                    "secondary", now, now + timedelta(hours=1), 85.0, 100.0, reset_at, "secondary-constrained"
                ),
                quota_observation(
                    "tertiary", now, now + timedelta(hours=1), 100.0, 100.0, reset_at, "tertiary-exhausted"
                ),
                quota_observation(
                    "stale-seat",
                    now - timedelta(hours=3),
                    now - timedelta(hours=2),
                    10.0,
                    100.0,
                    now + timedelta(hours=2),
                    "stale-seat",
                ),
            ]
        )
        ingest_statuses = [request_json(base + "/v1/observations", "POST", item)[0] for item in observations]
        failures += not report(
            "positive: dashboard fixture observations ingest through the observations API",
            all(status == 201 for status in ingest_statuses),
            str(ingest_statuses),
        )

        status, html, headers = request(base + "/")
        html_checks = {
            "state-available": "state-available" in html,
            "state-constrained": "state-constrained" in html,
            "state-exhausted": "state-exhausted" in html,
            "state-unknown": "state-unknown" in html,
            "stale-row": "is-stale" in html and "stale-seat" in html,
            "empty-row": "empty-seat" in html,
            "provenance": "dashboard-validation-probe" in html and "badge" in html,
            "burn-inference": "/h" in html and "inference (" in html and "confidence" in html,
            "manual-controls": 'data-state="available"' in html
            and 'data-state="exhausted"' in html
            and 'data-state="disabled"' in html,
            "reset-control": "datetime-local" in html,
            "no-framework": "<script src" not in html and "<link" not in html and "cdn" not in html.lower(),
        }
        failures += not report(
            "positive: server-rendered dashboard renders fixture fleet states, staleness, provenance, "
            "inference, and controls",
            status == 200 and "text/html" in headers.get("Content-Type", "") and all(html_checks.values()),
            json.dumps({"status": status, "checks": html_checks}),
        )
        csp = headers.get("Content-Security-Policy", "")
        failures += not report(
            "positive: dashboard has a restrictive CSP and no external dependency surface",
            "default-src 'none'" in csp and "connect-src 'self'" in csp,
            csp,
        )

        status_doc, forecast_doc = None, None
        code, status_doc, _ = request_json(base + "/v1/status")
        forecast_code, forecast_doc, _ = request_json(base + "/v1/forecast?horizon=24h")
        primary_forecast = next(
            (item for item in forecast_doc.get("seats", []) if item["identity"]["seat"] == "primary"), {}
        )
        stale_status = next(
            (item for item in status_doc.get("seats", []) if item["identity"]["seat"] == "stale-seat"), {}
        )
        api_ok = (
            code == 200
            and forecast_code == 200
            and primary_forecast.get("inference", {}).get("burn_rate_per_hour", 0) > 0
            and primary_forecast.get("inference", {}).get("projected_exhausted_at")
            and stale_status.get("latest_provenance", {}).get("source") == "dashboard-validation-probe"
        )
        failures += not report(
            "positive: forecast API exposes labeled burn-rate inference used by the dashboard",
            api_ok,
            json.dumps(primary_forecast),
        )

        manual_reset = iso(now + timedelta(hours=2))
        manual_now = datetime.now(timezone.utc)
        disabled = manual_observation("primary", "disabled", manual_reset, manual_now)
        disabled_result = request_json(base + "/v1/observations", "POST", disabled)
        code, after_disabled, _ = request_json(base + "/v1/status")
        primary = next((item for item in after_disabled.get("seats", []) if item["identity"]["seat"] == "primary"), {})
        disabled_ok = (
            disabled_result[0] == 201
            and code == 200
            and primary.get("state") == "disabled"
            and primary.get("reset_at") == manual_reset
            and primary.get("provenance", {}).get("kind") == "manual"
        )
        failures += not report(
            "positive: dashboard-shaped manual disable attestation round-trips through the observations API "
            "with reset time",
            disabled_ok,
            json.dumps({"post": disabled_result, "seat": primary}),
        )

        pick_disabled = request_json(base + "/v1/pick", "POST", {"requirements": {}})
        disabled_excluded = any(
            item.get("identity", {}).get("seat") == "primary" and "state_disabled" in item.get("reasons", [])
            for item in pick_disabled[1].get("excluded", [])
        )
        failures += not report(
            "negative: a fresh disabled attestation excludes the seat from allocation picks",
            pick_disabled[0] == 200 and disabled_excluded,
            json.dumps(pick_disabled),
        )

        available = manual_observation("primary", "available", manual_reset, manual_now + timedelta(seconds=2))
        available_result = request_json(base + "/v1/observations", "POST", available)
        code, after_available, _ = request_json(base + "/v1/status")
        primary = next((item for item in after_available.get("seats", []) if item["identity"]["seat"] == "primary"), {})
        available_ok = (
            available_result[0] == 201
            and code == 200
            and primary.get("state") == "available"
            and primary.get("provenance", {}).get("source") == "operator-dashboard"
        )
        failures += not report(
            "positive: dashboard-shaped manual available attestation re-enables a disabled seat",
            available_ok,
            json.dumps({"post": available_result, "seat": primary}),
        )
        pick_available = request_json(base + "/v1/pick", "POST", {"requirements": {}})
        available_candidate = any(
            item.get("identity", {}).get("seat") == "primary" for item in pick_available[1].get("candidates", [])
        )
        failures += not report(
            "positive: re-enabled seat returns to allocation pick candidates",
            pick_available[0] == 200 and available_candidate,
            json.dumps(pick_available),
        )

        invalid = dict(available)
        invalid.pop("schema_version")
        invalid["observation_id"] += "-invalid"
        invalid["idempotency_key"] += "-invalid"
        invalid_result = request_json(base + "/v1/observations", "POST", invalid)
        failures += not report(
            "negative: malformed dashboard manual attestation is rejected by schema validation",
            invalid_result[0] == 422,
            json.dumps(invalid_result),
        )
    finally:
        stop_server(server)
    return failures


def validate_authenticated_shell(config_path, db_path):
    failures = 0
    import os

    remote = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_WRITE", "read_env": "MW_READ"}},
        "seats": [],
    }
    config_path.write_text(json.dumps(remote), encoding="utf-8")
    env = os.environ.copy()
    env["MW_WRITE"] = "write-dashboard-validation"
    env["MW_READ"] = "read-dashboard-validation"
    server, base, started = start_server(config_path, db_path, env)
    try:
        code, html, _headers = request(base + "/")
        unauth_code, _status_body, _ = request_json(base + "/v1/status")
        read_code, status_body, _ = request_json(base + "/v1/status", token="read-dashboard-validation")
        shell_ok = (
            started
            and code == 200
            and "Fleet data is not embedded" in html
            and "sessionStorage" in html
            and unauth_code == 401
            and read_code == 200
        )
        failures += not report(
            "positive: authenticated mode serves a data-free shell while API data remains bearer-protected",
            shell_ok,
            json.dumps(
                {
                    "html": code,
                    "unauth_status": unauth_code,
                    "read_status": read_code,
                    "seats": len(status_body.get("seats", [])) if isinstance(status_body, dict) else None,
                }
            ),
        )
    finally:
        stop_server(server)
    return failures


def main():
    failures = 0
    failures += not validate_html_escaping()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = root / "dashboard-config.json"
        write_fixture_config(config)
        failures += validate_dashboard_http(config, root / "dashboard.db")
        failures += validate_authenticated_shell(root / "auth-config.json", root / "auth-dashboard.db")
    if failures:
        print(f"FAIL: {failures} dashboard validation case(s) failed")
        return 1
    print("PASS: all dashboard validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
