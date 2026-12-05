"""Retention/rollup unit tests (gh-71)."""

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from metewright.cli import prune_audit_observation, resolve_retention, run
from metewright.probes import base_observation
from metewright.service import status_document
from metewright.store import ObservationStore


def _obs(sig_type, days_old, facts=None, unit=None, window=None):
    observation = base_observation(
        {"provider": "testp", "account": "a1", "seat": "s1"},
        {"type": sig_type, "unit": unit, "window": window, "facts": facts or {}},
        "probe",
        "test",
    )
    observation["observed_at"] = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    observation["idempotency_key"] = f"test-retention/{uuid.uuid4()}"
    return observation


def _seeded_store(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs("collector_health", 10, {"status": "ok"}))
    store.ingest(_obs("collector_health", 10, {"status": "ok"}))
    store.ingest(_obs("quota_usage", 40, {"used": 50, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"}))
    store.ingest(_obs("quota_usage", 40, {"used": 60, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"}))
    store.ingest(_obs("quota_usage", 1, {"used": 70, "limit": 100}, "percent", {"kind": "weekly", "duration": "P7D"}))
    store.ingest(_obs("collector_health", 1, {"status": "ok"}))
    return store


def test_prune_dry_run_reports_only(tmp_path):
    store = _seeded_store(tmp_path)
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20, dry_run=True)
    assert summary["health_rows_eligible"] == 2
    assert summary["observations_eligible"] == 2
    assert summary["rollup_groups"] == 1
    assert summary["health_deleted"] == 0
    assert store.observation_count() == 6
    assert store.rollup_count() == 0


def test_prune_deletes_and_rolls_up(tmp_path):
    store = _seeded_store(tmp_path)
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20)
    assert summary["health_deleted"] == 2
    assert summary["observations_deleted"] == 2
    assert summary["rollups_written"] == 1
    assert store.observation_count() == 2  # recent quota + recent health survive
    assert store.rollup_count() == 1
    row = store.connection.execute(f"SELECT * FROM {store._t('observation_rollups')}").fetchone()
    assert row["min_used"] == 50 and row["max_used"] == 60 and row["last_used"] == 60
    assert row["observation_count"] == 2


def test_prune_restores_append_only_trigger(tmp_path):
    store = _seeded_store(tmp_path)
    store.prune(health_days=5, observation_days=30, rollup_days=20)
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(f"DELETE FROM {store._t('observations')}")


def test_prune_export_writes_jsonl(tmp_path):
    store = _seeded_store(tmp_path)
    export = tmp_path / "pruned.jsonl"
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20, export_path=str(export))
    lines = export.read_text().strip().splitlines()
    assert summary["exported"] == 2
    assert len(lines) == 2
    assert all(json.loads(line)["signal"]["type"] == "quota_usage" for line in lines)


def test_prune_empty_store_noop(tmp_path):
    store = ObservationStore(tmp_path / "empty.db")
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20)
    assert summary["health_deleted"] == 0 and summary["observations_deleted"] == 0
    assert summary["rollups_written"] == 0


def test_prune_rolls_up_non_percent_used(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs("quota_usage", 40, {"used": 5000}, "requests", {"kind": "daily", "duration": "P1D"}))
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20)
    assert summary["observations_deleted"] == 1
    assert summary["rollups_written"] == 1
    row = store.connection.execute(f"SELECT * FROM {store._t('observation_rollups')}").fetchone()
    assert row["unit"] == "requests" and row["max_used"] == 5000


def test_prune_skips_non_numeric_used(tmp_path):
    store = ObservationStore(tmp_path / "mw.db")
    store.ingest(_obs("quota_usage", 40, {"used": "unknown"}, "percent", {"kind": "daily", "duration": "P1D"}))
    summary = store.prune(health_days=5, observation_days=30, rollup_days=20)
    assert summary["observations_deleted"] == 1
    assert summary["rollups_written"] == 0


def test_resolve_retention_defaults():
    assert resolve_retention({}) == {"observation_days": 90, "health_days": 7, "rollup_days": 30}


def test_resolve_retention_config():
    config = {"retention": {"max_observation_age_days": 30, "health_days": 5, "rollup_days": 20}}
    assert resolve_retention(config) == {"observation_days": 30, "health_days": 5, "rollup_days": 20}


def test_resolve_retention_env_override(monkeypatch):
    monkeypatch.setenv("MW_RETENTION_DAYS", "14")
    config = {"retention": {"max_observation_age_days": 30, "health_days": 5}}
    assert resolve_retention(config)["observation_days"] == 14


def test_prune_audit_observation():
    from metewright.security import sanitize_observation
    from metewright.validation import validate_observation

    obs = prune_audit_observation(
        {"health_deleted": 1, "observations_deleted": 2, "rollups_written": 1},
        {"observation_days": 30, "health_days": 5, "rollup_days": 20},
    )
    assert validate_observation(sanitize_observation(obs)) == []
    assert obs["signal"]["type"] == "prune_run"


def test_status_reports_store_stats(tmp_path):
    store = _seeded_store(tmp_path)
    document = status_document(store, {"seats": []})
    assert document["fleet"]["store"]["db_bytes"] > 0
    assert document["fleet"]["store"]["rollup_count"] == 0


def test_db_bytes_memory_store():
    store = ObservationStore(":memory:")
    assert store.db_bytes() == 0


def test_cli_prune_command(tmp_path, capsys):
    store = _seeded_store(tmp_path)
    store.close()
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "schema_version": "metewright.config.v1",
                "seats": [],
                "retention": {"max_observation_age_days": 30, "health_days": 5, "rollup_days": 20},
            }
        )
    )
    rc = run(["prune", "--db", str(tmp_path / "mw.db"), "--config", str(cfg), "--dry-run"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["dry_run"] is True and out["health_rows_eligible"] == 2

    rc = run(["prune", "--db", str(tmp_path / "mw.db"), "--config", str(cfg)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["health_deleted"] == 2 and out["observations_deleted"] == 2
    assert out["audit"] == "journaled"
