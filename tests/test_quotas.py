from __future__ import annotations

import json
from pathlib import Path

from metewright.cli import print_quotas
from metewright.ingest import ingest_validated
from metewright.service import quotas_document as _quota_lines
from metewright.store import SqliteStore

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}


def _quota(window_duration, limit_kind, used, limit):
    obs = json.loads((ROOT / "examples/observations/valid-quota-usage.json").read_text())
    obs["observation_id"] = f"obs-{limit_kind}"
    obs["idempotency_key"] = f"claude/work/primary/quota/{limit_kind}"
    obs["signal"] = {
        "type": "quota_usage",
        "unit": "percent",
        "window": {"kind": "rolling", "duration": window_duration},
        "facts": {"used": used, "limit": limit, "limit_kind": limit_kind, "reset_at": "2026-12-05T12:00:00Z"},
    }
    return obs


def _seat_state():
    obs = json.loads((ROOT / "examples/observations/valid-quota-usage.json").read_text())
    obs["observation_id"] = "obs-state"
    obs["idempotency_key"] = "claude/work/primary/state"
    obs["signal"] = {
        "type": "seat_state",
        "unit": None,
        "window": None,
        "facts": {"state": "available", "reset_at": None},
    }
    return obs


def test_quota_lines_reports_every_window():
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, _quota("PT5H", "session", 40, 100))["accepted"]
        assert ingest_validated(store, _quota("P7D", "weekly_all", 90, 100))["accepted"]

        document = _quota_lines(store, CONFIG)

        assert len(document["seats"]) == 2
        windows = {row["window"]: row for row in document["seats"]}
        assert set(windows) == {"PT5H/session", "P7D/weekly_all"}
        assert windows["PT5H/session"]["quota"].startswith("40/100 percent")
        assert windows["P7D/weekly_all"]["quota"].startswith("90/100 percent")
    finally:
        store.close()


def test_quota_lines_falls_back_when_no_quota_signal(capsys):
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, _seat_state())["accepted"]

        document = _quota_lines(store, CONFIG)
        print_quotas(document)

        assert len(document["seats"]) == 1
        row = document["seats"][0]
        assert row["window"] == "-"
        assert row["quota"] == "-"
        assert "WINDOW" in capsys.readouterr().out
    finally:
        store.close()


def test_quota_lines_labels_fresh_and_stale():
    store = SqliteStore(":memory:")
    try:
        fresh_obs = _quota("PT5H", "session", 40, 100)
        fresh_obs["stale_after"] = "2999-01-01T00:00:00Z"
        assert ingest_validated(store, fresh_obs)["accepted"]
        assert _quota_lines(store, CONFIG)["seats"][0]["freshness"] == "fresh"
    finally:
        store.close()

    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, _quota("PT5H", "session", 40, 100))["accepted"]
        assert _quota_lines(store, CONFIG)["seats"][0]["freshness"] == "stale"
    finally:
        store.close()


def _credit(remaining=20, expires_at="2999-01-01T00:00:00Z"):
    obs = json.loads((ROOT / "examples/observations/valid-quota-usage.json").read_text())
    obs["observation_id"] = "obs-credit"
    obs["idempotency_key"] = "claude/work/primary/credit"
    obs["signal"] = {
        "type": "credit_balance",
        "unit": "credits",
        "window": {"kind": "unknown", "duration": None},
        "facts": {"remaining": remaining, "expires_at": expires_at, "pool": "signup"},
    }
    return obs


def test_quota_lines_show_credit_expiry_distinct_from_reset():
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, _quota("PT5H", "session", 40, 100))["accepted"]
        assert ingest_validated(store, _credit())["accepted"]

        document = _quota_lines(store, CONFIG)
        rows = document["seats"]
        credit_rows = [row for row in rows if row.get("type") == "credit"]
        quota_rows = [row for row in rows if row.get("type") == "quota"]
        assert len(credit_rows) == 1
        assert len(quota_rows) == 1
        assert credit_rows[0]["expires_at"] == "2999-01-01T00:00:00Z"
        assert credit_rows[0]["reset_at"] == "-"
        assert quota_rows[0]["expires_at"] == "-"
        assert document["status"]["seats"][0]["credits"][0]["pool"] == "signup"
    finally:
        store.close()


def test_quota_lines_render_unknown_credit_balance_without_inventing_expiry():
    store = SqliteStore(":memory:")
    try:
        assert ingest_validated(store, _credit(None, None))["accepted"]
        rows = _quota_lines(store, CONFIG)["seats"]
        credit_rows = [row for row in rows if row.get("type") == "credit"]
        assert len(credit_rows) == 1
        assert credit_rows[0]["quota"] == "credits balance unknown"
        assert credit_rows[0]["expires_at"] == "unknown"
        assert credit_rows[0]["reset_at"] == "-"
    finally:
        store.close()
