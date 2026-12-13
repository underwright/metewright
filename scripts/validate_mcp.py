#!/usr/bin/env python3
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def observation(now):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": "obs-mcp-validation-1",
        "idempotency_key": "mcp-validation/claude/work/primary/1",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "observer": {"node": "mcp-node", "harness": "mcp-harness"},
        },
        "provenance": {"kind": "probe", "source": "mcp-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 20, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
        },
    }


async def exercise_mcp(db_path, config_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "metewright", "mcp", "--db", str(db_path), "--config", str(config_path)],
        cwd=ROOT,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            tools = await session.list_tools()
            tool_names = sorted(tool.name for tool in tools.tools)
            fleet_before = await session.call_tool("quota_status", {})
            valid_observation = observation(datetime.now(timezone.utc))
            valid = await session.call_tool("report_quota_observation", {"observation": valid_observation})
            duplicate = await session.call_tool("report_quota_observation", {"observation": valid_observation})
            agents = await session.call_tool(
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
            )
            invalid_agents = await session.call_tool("agents_status", {"required": []})
            availability = await session.call_tool(
                "quota_status", {"provider": "claude", "account": "work", "seat": "primary"}
            )
            forecast = await session.call_tool("quota_forecast", {"horizon": "24h"})
            pick = await session.call_tool(
                "pick_capacity",
                {"requirements": {"model_tier": "light", "min_context_tokens": 1000, "features": ["chat"]}},
            )
            invalid_observation = await session.call_tool("report_quota_observation", {"observation": {"x": 1}})
            invalid_horizon = await session.call_tool("quota_forecast", {"horizon": "bogus"})
            invalid_pick = await session.call_tool("pick_capacity", {"requirements": {"model_tier": "enormous"}})
            fleet_after = await session.call_tool("quota_status", {})
            return {
                "initialized": initialized,
                "tool_names": tool_names,
                "fleet_before": fleet_before,
                "valid": valid,
                "duplicate": duplicate,
                "agents": agents,
                "invalid_agents": invalid_agents,
                "availability": availability,
                "forecast": forecast,
                "pick": pick,
                "invalid_observation": invalid_observation,
                "invalid_horizon": invalid_horizon,
                "invalid_pick": invalid_pick,
                "fleet_after": fleet_after,
            }


def structured(result):
    return getattr(result, "structured_content", None) or {}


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
        try:
            results = anyio.run(exercise_mcp, db_path, config_path)
        except Exception as exc:
            print(f"FAIL MCP validation harness could not exercise stdio server: {exc}")
            return 1

    expected_tools = [
        "agents_status",
        "annotate_observation",
        "collect_now",
        "current_quotas",
        "disable_seat",
        "fleet_snapshots",
        "pick_capacity",
        "quota_forecast",
        "quota_status",
        "register_seat",
        "report_quota_observation",
        "seat_series",
    ]
    failures += not report(
        "positive: MCP initialize and tools/list expose the full tool surface",
        results["initialized"].server_info.name == "metewright" and results["tool_names"] == expected_tools,
        json.dumps(results["tool_names"]),
    )

    before = structured(results["fleet_before"])
    failures += not report(
        "positive: quota_status without identity returns explicit empty fleet status",
        before.get("schema_version") == "metewright.status.v1"
        and before.get("fleet", {}).get("observation_count") == 0
        and before.get("seats", [{}])[0].get("state") == "unknown",
        json.dumps(before.get("fleet")),
    )

    valid = structured(results["valid"])
    duplicate = structured(results["duplicate"])
    failures += not report(
        "positive: report_quota_observation validates, appends, and preserves idempotent duplicates",
        valid.get("accepted") is True
        and valid.get("duplicate") is False
        and duplicate.get("accepted") is True
        and duplicate.get("duplicate") is True
        and duplicate.get("sequence") == valid.get("sequence"),
        json.dumps({"valid": valid, "duplicate": duplicate}),
    )

    availability = structured(results["availability"])
    availability_ok = (
        availability.get("schema_version") == "metewright.availability.v1"
        and availability.get("snapshot", {}).get("state", {}).get("value") == "available"
        and availability.get("freshness", {}).get("fresh") is True
    )
    failures += not report(
        "positive: agents_status reports ready launchable evidence",
        structured(results["agents"]).get("schema_version") == "metewright.agents-status.v1"
        and structured(results["agents"]).get("agents", [{}])[0].get("status") == "ready"
        and structured(results["agents"]).get("agents", [{}])[0].get("launchable") is True,
        json.dumps(structured(results["agents"]).get("agents", [{}])[0].get("status")),
    )
    failures += not report(
        "negative: agents_status rejects an empty required list",
        bool(
            structured(results["invalid_agents"]).get("error") or getattr(results["invalid_agents"], "is_error", False)
        ),
        json.dumps(structured(results["invalid_agents"]))[:200],
    )
    failures += not report(
        "positive: quota_status uses the shared availability derivation path",
        availability_ok,
        json.dumps(availability.get("snapshot", {}).get("state")),
    )

    forecast = structured(results["forecast"])
    forecast_ok = (
        forecast.get("schema_version") == "metewright.forecast.v1"
        and len(forecast.get("seats", [])) == 1
        and forecast["seats"][0]["facts"]["state"] == "available"
    )
    failures += not report(
        "positive: quota_forecast uses the shared deterministic forecast path",
        forecast_ok,
        json.dumps(forecast.get("seats")),
    )

    pick = structured(results["pick"])
    pick_ok = (
        pick.get("schema_version") == "metewright.pick.v1"
        and len(pick.get("candidates", [])) == 1
        and pick["candidates"][0]["identity"]["seat"] == "primary"
        and pick.get("advisory") is True
    )
    failures += not report(
        "positive: pick_capacity returns advisory pre-flight ranking through shared pick logic",
        pick_ok,
        json.dumps(pick),
    )

    invalid = structured(results["invalid_observation"])
    invalid_ok = (
        invalid.get("accepted") is False and invalid.get("errors") and results["invalid_observation"].is_error is False
    )
    failures += not report(
        "negative: malformed passive observation is rejected without a protocol crash",
        bool(invalid_ok),
        json.dumps(invalid),
    )

    failures += not report(
        "negative: malformed forecast horizon is rejected as a tool error",
        results["invalid_horizon"].is_error is True and "duration" in str(results["invalid_horizon"].content),
        str(results["invalid_horizon"].content),
    )
    failures += not report(
        "negative: invalid pick requirements are rejected as a tool error",
        results["invalid_pick"].is_error is True and "model_tier" in str(results["invalid_pick"].content),
        str(results["invalid_pick"].content),
    )

    after = structured(results["fleet_after"])
    failures += not report(
        "negative: rejected observation does not enter the append-only journal",
        after.get("fleet", {}).get("observation_count") == 1,
        json.dumps(after.get("fleet")),
    )

    cli_help = subprocess.run(
        [sys.executable, "-m", "metewright", "--help"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    failures += not report(
        "positive: metewright mcp CLI surface is discoverable",
        cli_help.returncode == 0 and "serve the MCP tool surface" in cli_help.stdout,
        cli_help.stderr.strip(),
    )

    if failures:
        print(f"FAIL: {failures} MCP validation case(s) failed")
        return 1
    print("PASS: all MCP validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
