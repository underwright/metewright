#!/usr/bin/env python3
"""Validator for gh-112: MCP streamable-HTTP transport + tool parity.

Spins `metewright mcp --http 127.0.0.1:PORT` on a temp store + temp config with
service auth configured (distinct read/write tokens), then drives a real MCP
client handshake over streamable-HTTP. Asserts:

- positive: initialize + tools/list works; all parity tools present
- positive: quota_status returns the fleet status document (read token)
- positive: report_quota_observation accepts a valid observation (write token)
- positive: seat_series / fleet_snapshots return documents (read token)
- positive: register_seat works with the write token
- negative: report_quota_observation with the read token is refused
- negative: unauthenticated request gets no session (401/403)
- negative: register_seat with the read token is refused

Prints PASS/FAIL per case; exits non-zero on any failure."""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import httpx2  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from validate_seat_crud import READ_TOKEN, WRITE_TOKEN, cli_command, free_port, report  # noqa: E402


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(suffix, observed_at):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-mcp-{suffix}",
        "idempotency_key": f"mcp-validation/{suffix}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "node-a", "harness": "mcp-fixture"},
        },
        "provenance": {"kind": "probe", "source": "mcp-http-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=2)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "weekly", "duration": "P7D"},
            "facts": {
                "used": 10,
                "limit": 100,
                "limit_kind": "weekly",
                "reset_at": iso(observed_at + timedelta(days=3)),
            },
        },
    }


def connect(url, token):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return streamable_http_client(url, http_client=httpx2.AsyncClient(headers=headers))


async def run_cases(url):
    failures = 0

    async with connect(url, WRITE_TOKEN) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            expected = {
                "quota_status",
                "quota_forecast",
                "agents_status",
                "report_quota_observation",
                "pick_capacity",
                "seat_series",
                "fleet_snapshots",
                "register_seat",
                "disable_seat",
                "annotate_observation",
            }
            failures += not report(
                "positive: initialize + tools/list over streamable-http", expected <= names, str(names)
            )

            status = await session.call_tool("quota_status", {})
            status_doc = json.loads(status.content[0].text) if status.content else status.structuredContent or {}
            status_ok = status_doc.get("schema_version") == "metewright.status.v1" or "seats" in status_doc
            failures += not report("positive: quota_status returns fleet document", status_ok, str(status_doc)[:200])

            obs = quota_observation("mcp-0", datetime.now(timezone.utc).replace(microsecond=0))
            ingested = await session.call_tool("report_quota_observation", {"observation": obs})
            ingested_ok = not ingested.is_error
            failures += not report(
                "positive: report_quota_observation accepts valid observation (write token)",
                ingested_ok,
                str(ingested.content)[:200],
            )

            series = await session.call_tool(
                "seat_series", {"provider": "claude", "seat": "primary", "account": "work"}
            )
            failures += not report(
                "positive: seat_series returns a document", not series.is_error, str(series.content)[:200]
            )

            snaps = await session.call_tool("fleet_snapshots", {})
            failures += not report(
                "positive: fleet_snapshots returns a document", not snaps.is_error, str(snaps.content)[:200]
            )

            created = await session.call_tool(
                "register_seat", {"provider": "newco", "seat": "beta", "capabilities": {"model_tier": "medium"}}
            )
            created_ok = not created.is_error and "created" in (created.content[0].text if created.content else "")
            failures += not report(
                "positive: register_seat works with write token", created_ok, str(created.content)[:200]
            )

            disabled = await session.call_tool("disable_seat", {"provider": "newco", "seat": "beta"})
            failures += not report(
                "positive: disable_seat works with write token", not disabled.is_error, str(disabled.content)[:200]
            )

    async with connect(url, READ_TOKEN) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            denied_write = await session.call_tool(
                "report_quota_observation", {"observation": quota_observation("denied", datetime.now(timezone.utc))}
            )
            failures += not report(
                "negative: report_quota_observation refused with read token",
                denied_write.is_error,
                str(denied_write.content)[:200],
            )
            denied_reg = await session.call_tool("register_seat", {"provider": "x", "seat": "y"})
            failures += not report(
                "negative: register_seat refused with read token",
                denied_reg.is_error,
                str(denied_reg.content)[:200],
            )
            status = await session.call_tool("quota_status", {})
            failures += not report("positive: read token still reads (quota_status)", not status.is_error)

    try:
        async with connect(url, None) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                failures += not report("negative: unauthenticated initialize refused", False)
    except Exception:
        failures += not report("negative: unauthenticated initialize refused", True)

    return failures


def main():
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_MCP_WRITE", "read_env": "MW_MCP_READ"}},
        "seats": [{"provider": "claude", "account": "work", "seat": "primary"}],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "mcp.db"
        port = free_port()
        import os

        env = dict(os.environ, MW_MCP_WRITE=WRITE_TOKEN, MW_MCP_READ=READ_TOKEN)
        server = subprocess.Popen(
            [*cli_command(), "mcp", "--db", str(db_path), "--config", str(config_path), "--http", f"127.0.0.1:{port}"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(60):
                if server.poll() is not None:
                    break
                try:
                    import socket

                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        started = True
                        break
                except OSError:
                    time.sleep(0.1)
            failures = 0 if report("positive: mcp --http binds the port", started) else 1
            if not started:
                if server.poll() is not None:
                    print(server.stderr.read()[-1000:])
                return 1
            url = f"http://127.0.0.1:{port}/mcp"
            failures += asyncio.run(run_cases(url))
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    if failures:
        print(f"FAIL: {failures} MCP HTTP validation case(s) failed")
        return 1
    print("PASS: all MCP HTTP validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
