from __future__ import annotations

import json
from datetime import UTC, datetime

from metewright.agents import (
    agents_status_document,
    parse_agent_arg,
    resolve_required,
    validate_required,
)
from metewright.cli import run
from metewright.ingest import ingest_validated
from metewright.probes import base_observation
from metewright.store import SqliteStore

IDENTITY = {"provider": "codex", "account": "work", "seat": "primary"}
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def _options(observed_at="2026-12-05T10:00:00Z", stale_after="2026-12-05T10:15:00Z"):
    return {**IDENTITY, "observed_at": observed_at, "stale_after": stale_after}


def _quota(duration="PT5H", limit_kind="session", used=40, reset_at="2026-12-05T12:00:00Z", unit="percent"):
    return {
        "type": "quota_usage",
        "unit": unit,
        "window": {"kind": "rolling", "duration": duration},
        "facts": {"used": used, "limit": 100, "limit_kind": limit_kind, "reset_at": reset_at},
    }


def _required(agent_id="codex@dev-eastus2", **overrides):
    item = {
        "agent_id": agent_id,
        "node": "dev-eastus2",
        "harness": "codex",
        "provider": "codex",
        "account": "work",
        "seat": "primary",
    }
    item.update(overrides)
    return {"required": [item]}


def _seed(store, *signals, options=None):
    for signal in signals:
        assert ingest_validated(store, base_observation(options or _options(), signal, "probe", "test-probe"))[
            "accepted"
        ]


def test_agents_status_ready_with_all_windows():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(), _quota("P7D", "weekly_all", 60))
        document = agents_status_document(store, {}, _required(), NOW)

        assert document["schema_version"] == "metewright.agents-status.v1"
        assert document["required_count"] == 1
        assert document["summary"]["ready"] == 1
        assert document["summary"]["launchable"] == 1
        agent = document["agents"][0]
        assert agent["agent_id"] == "codex@dev-eastus2"
        assert agent["status"] == "ready"
        assert agent["launchable"] is True
        assert agent["freshness"]["fresh"] is True
        assert {window["window_label"] for window in agent["quota_windows"]} == {"session", "weekly_all"}
    finally:
        store.close()


def test_agents_status_missing_when_no_observations():
    store = SqliteStore(":memory:")
    try:
        document = agents_status_document(store, {}, _required(), NOW)
        agent = document["agents"][0]

        assert agent["status"] == "missing"
        assert agent["launchable"] is False
        assert "no_observations" in agent["reasons"]
        assert document["summary"]["missing"] == 1
    finally:
        store.close()


def test_agents_status_stale_evidence_is_not_launchable():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(), options=_options(observed_at="2026-12-05T08:00:00Z", stale_after="2026-12-05T09:00:00Z"))
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "stale"
        assert agent["launchable"] is False
        assert "no_fresh_evidence" in agent["reasons"]
    finally:
        store.close()


def test_agents_status_exhausted_blocks_launch_and_reports_reset():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(used=100))
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "exhausted"
        assert agent["launchable"] is False
        assert agent["reset_at"] == "2026-12-05T12:00:00Z"
        assert "state_exhausted" in agent["reasons"]
    finally:
        store.close()


def test_agents_status_one_exhausted_window_blocks_available_window():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(used=40), _quota("P7D", "weekly_all", 100))
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "exhausted"
        assert agent["launchable"] is False
    finally:
        store.close()


def test_agents_status_constrained_is_launchable_with_warning():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(used=90))
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "constrained"
        assert agent["launchable"] is True
        assert "state_constrained" in agent["reasons"]
    finally:
        store.close()


def test_agents_status_expired_reset_no_longer_blocks():
    store = SqliteStore(":memory:")
    try:
        _seed(store, _quota(used=100, reset_at="2026-12-05T09:00:00Z"))
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "ready"
        assert agent["launchable"] is True
    finally:
        store.close()


def test_agents_status_cost_budget_uses_normalized_window_state():
    signal = {
        "type": "cost_budget",
        "unit": "usd",
        "window": {"kind": "billing_period", "duration": None},
        "facts": {"spent": 90.0, "cap": 100.0, "reset_at": "2026-12-31T00:00:00Z", "currency": "USD"},
    }
    store = SqliteStore(":memory:")
    try:
        _seed(store, signal)
        agent = agents_status_document(store, {}, _required(), NOW)["agents"][0]

        assert agent["status"] == "constrained"
        assert agent["launchable"] is True
        assert agent["quota_windows"][0]["remaining"] == 10.0
    finally:
        store.close()


def test_required_list_validation_negatives():
    assert validate_required({"required": []}) != []
    assert validate_required({"required": [{"agent_id": "codex@node", "harness": "codex"}]}) == []
    assert validate_required({"required": [{"node": "node"}]}) != []
    errors = validate_required(
        {
            "required": [
                {"agent_id": "codex@node", "harness": "codex"},
                {"agent_id": "codex@node", "harness": "codex"},
            ]
        }
    )
    assert any("duplicated" in error for error in errors)
    assert validate_required({"required": [{"agent_id": "x@y", "harness": "x", "bogus": 1}]}) != []


def test_resolve_required_defaults_and_agent_id_parsing():
    resolved = resolve_required({"required": [{"agent_id": "codex@dev-eastus2"}]})
    assert resolved[0]["harness"] == "codex"
    assert resolved[0]["node"] == "dev-eastus2"
    assert resolved[0]["identity"] == {"provider": "codex", "account": None, "seat": "default"}


def test_parse_agent_arg_variants():
    assert parse_agent_arg("codex@n=codex/primary")["seat"] == "primary"
    assert parse_agent_arg("codex@n=codex/work/primary")["account"] == "work"


def test_agents_status_cli_json_and_strict(tmp_path):
    db = tmp_path / "mw.db"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": []}), encoding="utf-8")
    store = SqliteStore(db)
    try:
        _seed(store, _quota())
    finally:
        store.close()

    assert (
        run(
            [
                "agents-status",
                "--db",
                str(db),
                "--config",
                str(config),
                "--agent",
                "codex@n=codex/work/primary",
                "--json",
            ]
        )
        == 0
    )

    missing = run(
        [
            "agents-status",
            "--db",
            str(db),
            "--config",
            str(config),
            "--agent",
            "claude@n=claude/work/primary",
            "--strict",
        ]
    )
    assert missing == 2

    bad = run(["agents-status", "--db", str(db), "--config", str(config), "--agent", "not-a-mapping"])
    assert bad == 2
