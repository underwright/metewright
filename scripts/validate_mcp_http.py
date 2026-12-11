#!/usr/bin/env python3
"""Validate `metewright mcp --http HOST:PORT` (metewright#112).

Requirements: the metewright package and its `mcp` dependency importable by this interpreter.
Fixtures: temp store + temp config with read/write bearer tokens from env; the server runs as a
subprocess on a free loopback port and is terminated on exit. No shared state is touched.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

ROOT = Path(__file__).resolve().parents[1]
READ_TOKEN = "mw-read-validation-token"
WRITE_TOKEN = "mw-write-validation-token"
EXPECTED_TOOLS = ["agents_status", "pick_capacity", "quota_forecast", "quota_status", "report_quota_observation"]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def observation(now, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-mcp-http-{suffix}",
        "idempotency_key": f"mcp-http-validation/claude/work/primary/{suffix}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "mcp-node", "harness": "mcp-harness"},
        },
        "provenance": {"kind": "probe", "source": "mcp-http-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 20, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
        },
    }


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_port(port, proc, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def structured(result):
    return getattr(result, "structured_content", None) or {}


def is_error(result):
    return bool(getattr(result, "is_error", False))


def error_text(result):
    return " ".join(getattr(item, "text", "") for item in getattr(result, "content", []) or [])


async def session_calls(url, token, calls):
    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with create_mcp_http_client(headers=headers) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                tools = await session.list_tools()
                results = {"initialized": initialized, "tool_names": sorted(t.name for t in tools.tools)}
                for key, name, arguments in calls:
                    results[key] = await session.call_tool(name, arguments)
                return results


async def try_session(url, token, calls):
    try:
        return await session_calls(url, token, calls), None
    except BaseException as exc:  # noqa: BLE001 - transport rejection surfaces as an exception group
        return None, exc


def raw_initialize_status(url, token):
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "validate", "version": "0"},
            },
        }
    ).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def start_server(port, db_path, config_path, env):
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "metewright",
            "mcp",
            "--http",
            f"127.0.0.1:{port}",
            "--db",
            str(db_path),
            "--config",
            str(config_path),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "metewright.db"
        config_path = tmp_path / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "service": {"auth": {"read_env": "MW_VALIDATE_READ", "write_env": "MW_VALIDATE_WRITE"}},
                    "seats": [
                        {
                            "provider": "claude",
                            "account": "work",
                            "seat": "primary",
                            "capabilities": {
                                "context_tokens": 200000,
                                "model_tier": "heavy",
                                "features": ["chat", "tools"],
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ, MW_VALIDATE_READ=READ_TOKEN, MW_VALIDATE_WRITE=WRITE_TOKEN)

        # Negative: invalid bind string and a configured-but-unset token env are refused before serving.
        bad_bind = subprocess.run(
            [
                sys.executable,
                "-m",
                "metewright",
                "mcp",
                "--http",
                "nonsense",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        failures += not report(
            "negative: malformed --http bind is rejected",
            bad_bind.returncode == 2 and "HOST:PORT" in bad_bind.stderr,
            bad_bind.stderr.strip()[:200],
        )
        unset_env = {k: v for k, v in env.items() if k != "MW_VALIDATE_WRITE"}
        unset = subprocess.run(
            [
                sys.executable,
                "-m",
                "metewright",
                "mcp",
                "--http",
                f"127.0.0.1:{free_port()}",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
            ],
            cwd=ROOT,
            env=unset_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        failures += not report(
            "negative: configured write token env unset is refused (secure default)",
            unset.returncode == 2 and "write credential" in unset.stderr,
            unset.stderr.strip()[:200],
        )

        port = free_port()
        url = f"http://127.0.0.1:{port}/mcp"
        proc = start_server(port, db_path, config_path, env)
        try:
            if not wait_for_port(port, proc):
                output = proc.stdout.read() if proc.poll() is not None else ""
                print(f"FAIL MCP HTTP server did not start: {output[-500:]}")
                return 1
            now = datetime.now(timezone.utc)

            writer, writer_exc = anyio.run(
                try_session,
                url,
                WRITE_TOKEN,
                [
                    ("fleet_before", "quota_status", {}),
                    ("valid", "report_quota_observation", {"observation": observation(now, "1")}),
                    ("availability", "quota_status", {"provider": "claude", "account": "work", "seat": "primary"}),
                    ("forecast", "quota_forecast", {"horizon": "24h"}),
                    (
                        "agents",
                        "agents_status",
                        {
                            "required": [
                                {
                                    "agent_id": "claude@node-a",
                                    "harness": "claude",
                                    "provider": "claude",
                                    "account": "work",
                                    "seat": "primary",
                                }
                            ]
                        },
                    ),
                    ("pick", "pick_capacity", {"requirements": {"model_tier": "light", "features": ["chat"]}}),
                ],
            )
            reader, reader_exc = anyio.run(
                try_session,
                url,
                READ_TOKEN,
                [
                    ("status", "quota_status", {}),
                    ("denied_write", "report_quota_observation", {"observation": observation(now, "2")}),
                    ("fleet_after", "quota_status", {}),
                ],
            )
            anonymous, anonymous_exc = anyio.run(try_session, url, None, [("status", "quota_status", {})])
            wrong, wrong_exc = anyio.run(try_session, url, "not-a-token", [("status", "quota_status", {})])
            raw_status = {
                "none": raw_initialize_status(url, None),
                "wrong": raw_initialize_status(url, "not-a-token"),
                "read": raw_initialize_status(url, READ_TOKEN),
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    if writer is None or reader is None:
        print(f"FAIL MCP HTTP client sessions failed: writer={writer_exc!r} reader={reader_exc!r}")
        return 1

    failures += not report(
        "positive: initialize + tools/list over streamable HTTP expose the five tools",
        writer["initialized"].server_info.name == "metewright" and writer["tool_names"] == EXPECTED_TOOLS,
        json.dumps(writer["tool_names"]),
    )
    before = structured(writer["fleet_before"])
    failures += not report(
        "positive: quota_status returns the fleet status document",
        before.get("schema_version") == "metewright.status.v1"
        and before.get("fleet", {}).get("observation_count") == 0,
        json.dumps(before.get("fleet")),
    )
    valid = structured(writer["valid"])
    failures += not report(
        "positive: report_quota_observation with write token is accepted",
        valid.get("accepted") is True and valid.get("duplicate") is False,
        json.dumps(valid),
    )
    availability = structured(writer["availability"])
    failures += not report(
        "positive: quota_status for one seat reflects the ingested observation",
        availability.get("snapshot", {}).get("state", {}).get("value") == "available",
        json.dumps(availability.get("snapshot", {}).get("state")),
    )
    failures += not report(
        "positive: quota_forecast works over HTTP",
        structured(writer["forecast"]).get("schema_version") == "metewright.forecast.v1",
    )
    failures += not report(
        "positive: agents_status works over HTTP",
        structured(writer["agents"]).get("schema_version") == "metewright.agents-status.v1",
    )
    failures += not report(
        "positive: pick_capacity works over HTTP",
        structured(writer["pick"]).get("schema_version") == "metewright.pick.v1",
    )
    failures += not report(
        "positive: read token can call read tools",
        not is_error(reader["status"]) and structured(reader["status"]).get("schema_version") == "metewright.status.v1",
    )
    denied = reader["denied_write"]
    failures += not report(
        "negative: report_quota_observation with read token is denied",
        is_error(denied) and "forbidden" in error_text(denied),
        error_text(denied)[:200],
    )
    failures += not report(
        "negative: denied write did not enter the journal",
        structured(reader["fleet_after"]).get("fleet", {}).get("observation_count") == 1,
        json.dumps(structured(reader["fleet_after"]).get("fleet")),
    )
    failures += not report(
        "negative: no bearer token is rejected at the transport (401)",
        anonymous is None and raw_status["none"] == 401,
        f"http={raw_status['none']} client={type(anonymous_exc).__name__}",
    )
    failures += not report(
        "negative: unknown bearer token is rejected at the transport (401)",
        wrong is None and raw_status["wrong"] == 401,
        f"http={raw_status['wrong']} client={type(wrong_exc).__name__}",
    )
    failures += not report(
        "positive: raw initialize POST with read token is not rejected by the gate",
        raw_status["read"] == 200,
        f"http={raw_status['read']}",
    )

    if failures:
        print(f"FAIL: {failures} MCP HTTP validation case(s) failed")
        return 1
    print("PASS: MCP streamable-HTTP transport validation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
