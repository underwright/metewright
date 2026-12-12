#!/usr/bin/env python3
"""Validator: on-demand current quotas/state surface (GET /v1/quotas,
POST /v1/collect, dashboard button, MCP current_quotas/collect_now).

Spins `metewright serve` on a temp store + temp config whose seat uses the
offline `fixture` probe (deterministic, no provider binaries). Asserts:

- positive: GET /v1/quotas returns metewright.quotas.v1 rows
- positive: POST /v1/collect runs the fixture probe, ingests its
  observation, and returns metewright.collect.v1 + refreshed quotas
- positive: POST /v1/collect {"probe": ...} narrows the cycle
- positive: MCP tools/list exposes current_quotas + collect_now; calls work
- negative: POST /v1/collect with read token -> 403, no token -> 401
- negative: GET /v1/quotas without token -> 401
- negative: POST /v1/collect unknown probe -> 400; non-object body -> 400
- negative: config with no probes -> POST /v1/collect 400 (second server)
- negative: MCP collect_now unknown probe -> tool error

Prints PASS/FAIL per case; exits non-zero on any failure."""

import asyncio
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

WRITE_TOKEN = "quotas-write-token-123"
READ_TOKEN = "quotas-read-token-456"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None, token=None, raw_body=None):
    data = raw_body if raw_body is not None else (None if payload is None else json.dumps(payload).encode("utf-8"))
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fixture_observation(observed_at):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-cq-fixture-0",
        "idempotency_key": "current-quotas-validation/fixture-0",
        "identity": {
            "provider": "fixture",
            "account": "lab",
            "seat": "alpha",
            "observer": {"node": "node-a", "harness": "fixture"},
        },
        "provenance": {"kind": "probe", "source": "fixture"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=2)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {
                "used": 25,
                "limit": 100,
                "limit_kind": "session",
                "reset_at": iso(observed_at + timedelta(hours=5)),
            },
        },
    }


def start_server(tmp_path, config, extra_env=None):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    db_path = tmp_path / "api.db"
    port = free_port()
    env = dict(os.environ, MW_CQ_WRITE=WRITE_TOKEN, MW_CQ_READ=READ_TOKEN)
    if extra_env:
        env.update(extra_env)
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
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        if server.poll() is not None:
            break
        try:
            code, _ = request_json(base + "/v1/status", token=READ_TOKEN)
            if code == 200:
                return server, base, db_path, config_path
        except (OSError, json.JSONDecodeError):
            time.sleep(0.1)
    return server, base, db_path, config_path


def stop_server(server):
    server.terminate()
    try:
        server.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        server.kill()
        server.communicate(timeout=5)


async def exercise_mcp(db_path, config_path):
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "metewright", "mcp", "--db", str(db_path), "--config", str(config_path)],
        cwd=ROOT,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            quotas = await session.call_tool("current_quotas", {})
            collect = await session.call_tool("collect_now", {})
            bad_probe = await session.call_tool("collect_now", {"probe": "does-not-exist"})
            return {
                "tool_names": sorted(tool.name for tool in tools.tools),
                "quotas": quotas,
                "collect": collect,
                "bad_probe": bad_probe,
            }


def structured(result):
    return getattr(result, "structured_content", None) or {}


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        fixture_path = tmp_path / "fixture-observation.json"
        fixture_path.write_text(json.dumps(fixture_observation(now)), encoding="utf-8")
        config = {
            "schema_version": "metewright.config.v1",
            "service": {"auth": {"write_env": "MW_CQ_WRITE", "read_env": "MW_CQ_READ"}},
            "seats": [
                {
                    "provider": "fixture",
                    "account": "lab",
                    "seat": "alpha",
                    "node": "node-a",
                    "harness": "fixture",
                    "probes": [{"name": "fixture", "options": {"fixture_file": str(fixture_path)}}],
                },
                {"provider": "claude", "account": "work", "seat": "primary"},
            ],
        }
        server, base, db_path, config_path = start_server(tmp_path, config)
        try:
            started = server.poll() is None
            failures += not report("positive: service starts", started)
            if not started:
                return 1

            quotas = request_json(base + "/v1/quotas", token=READ_TOKEN)
            rows = quotas[1].get("seats", [])
            quotas_ok = (
                quotas[0] == 200
                and quotas[1].get("schema_version") == "metewright.quotas.v1"
                and len(rows) == 2
                and any(row["seat"] == "fixture/lab/alpha" and row["window"] == "-" for row in rows)
                and quotas[1].get("status", {}).get("schema_version") == "metewright.status.v1"
            )
            failures += not report("positive: GET /v1/quotas returns quotas document", quotas_ok, str(quotas)[:300])

            collect = request_json(base + "/v1/collect", "POST", {}, token=WRITE_TOKEN)
            collections = collect[1].get("collections", [])
            collect_ok = (
                collect[0] == 200
                and collect[1].get("schema_version") == "metewright.collect.v1"
                and len(collections) == 1
                and collections[0].get("probe") == "fixture"
                and collections[0].get("status") == "ok"
                and all(o.get("accepted") for o in collections[0].get("ingest_outcomes", []))
            )
            failures += not report(
                "positive: POST /v1/collect runs configured probe and ingests", collect_ok, str(collect)[:400]
            )

            collected_rows = collect[1].get("quotas", {}).get("seats", [])
            refreshed_ok = any(
                row["seat"] == "fixture/lab/alpha" and row["window"] == "PT5H/session" and "25/100" in row["quota"]
                for row in collected_rows
            )
            failures += not report(
                "positive: collect response embeds refreshed quotas", refreshed_ok, str(collected_rows)[:300]
            )

            quotas_after = request_json(base + "/v1/quotas", token=READ_TOKEN)
            persisted_ok = quotas_after[0] == 200 and any(
                row["seat"] == "fixture/lab/alpha" and row["quota"].startswith("25/100")
                for row in quotas_after[1].get("seats", [])
            )
            failures += not report(
                "positive: collected evidence persisted for GET /v1/quotas", persisted_ok, str(quotas_after)[:300]
            )

            scoped = request_json(base + "/v1/collect", "POST", {"probe": "fixture"}, token=WRITE_TOKEN)
            scoped_ok = (
                scoped[0] == 200
                and len(scoped[1].get("collections", [])) == 1
                and scoped[1]["collections"][0]["probe"] == "fixture"
            )
            failures += not report("positive: POST /v1/collect narrows to named probe", scoped_ok, str(scoped)[:300])

            read_only = request_json(base + "/v1/collect", "POST", {}, token=READ_TOKEN)
            failures += not report(
                "negative: read-token collect -> 403",
                read_only[0] == 403 and read_only[1].get("error") == "write_forbidden",
                str(read_only),
            )

            no_auth = request_json(base + "/v1/collect", "POST", {})
            failures += not report(
                "negative: unauthenticated collect -> 401",
                no_auth[0] == 401 and no_auth[1].get("error") == "unauthorized",
                str(no_auth),
            )

            no_read = request_json(base + "/v1/quotas")
            failures += not report("negative: unauthenticated quotas -> 401", no_read[0] == 401, str(no_read))

            unknown_probe = request_json(base + "/v1/collect", "POST", {"probe": "does-not-exist"}, token=WRITE_TOKEN)
            failures += not report(
                "negative: unknown probe -> 400",
                unknown_probe[0] == 400 and unknown_probe[1].get("error") == "invalid_collect_request",
                str(unknown_probe),
            )

            bad_body = request_json(base + "/v1/collect", "POST", token=WRITE_TOKEN, raw_body=b"[1,2,3]")
            failures += not report("negative: non-object collect body -> 400", bad_body[0] == 400, str(bad_body))

            bad_probe_type = request_json(base + "/v1/collect", "POST", {"probe": 42}, token=WRITE_TOKEN)
            failures += not report("negative: non-string probe -> 400", bad_probe_type[0] == 400, str(bad_probe_type))
        finally:
            stop_server(server)

        # Second server: config without any probe task.
        tmp2 = tmp_path / "noprobes"
        tmp2.mkdir()
        server2, base2, _, _ = start_server(
            tmp2,
            {
                "schema_version": "metewright.config.v1",
                "service": {"auth": {"write_env": "MW_CQ_WRITE", "read_env": "MW_CQ_READ"}},
                "seats": [{"provider": "claude", "account": "work", "seat": "primary"}],
            },
        )
        try:
            empty_collect = request_json(base2 + "/v1/collect", "POST", {}, token=WRITE_TOKEN)
            failures += not report(
                "negative: config without probes -> 400",
                empty_collect[0] == 400 and empty_collect[1].get("error") == "invalid_collect_request",
                str(empty_collect),
            )
        finally:
            stop_server(server2)

        # MCP stdio surface.
        try:
            results = asyncio.run(exercise_mcp(db_path, config_path))
        except Exception as exc:
            print(f"FAIL MCP stdio harness could not run: {exc}")
            return 1
        tools_ok = {"current_quotas", "collect_now"} <= set(results["tool_names"])
        failures += not report(
            "positive: MCP tools/list exposes current_quotas + collect_now", tools_ok, str(results["tool_names"])
        )
        mcp_quotas = structured(results["quotas"])
        failures += not report(
            "positive: MCP current_quotas returns quotas document",
            mcp_quotas.get("schema_version") == "metewright.quotas.v1"
            and any(row["seat"] == "fixture/lab/alpha" for row in mcp_quotas.get("seats", [])),
            str(mcp_quotas)[:300],
        )
        mcp_collect = structured(results["collect"])
        failures += not report(
            "positive: MCP collect_now returns outcomes + quotas",
            mcp_collect.get("schema_version") == "metewright.collect.v1"
            and mcp_collect.get("collections", [{}])[0].get("status") == "ok"
            and mcp_collect.get("quotas", {}).get("schema_version") == "metewright.quotas.v1",
            str(mcp_collect)[:300],
        )
        failures += not report(
            "negative: MCP collect_now unknown probe -> tool error",
            getattr(results["bad_probe"], "is_error", False),
            str(results["bad_probe"])[:200],
        )

    if failures:
        print(f"FAIL: {failures} current-quotas validation case(s) failed")
        return 1
    print("PASS: all current-quotas validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
