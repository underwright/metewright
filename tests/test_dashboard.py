from __future__ import annotations

from datetime import datetime, timezone

from metewright.dashboard import render_dashboard
from metewright.store import SqliteStore


def test_render_dashboard_server_row_keeps_manual_controls_for_enabled_seat():
    store = SqliteStore(":memory:")
    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    page = render_dashboard(store, config, datetime.now(timezone.utc))
    assert 'data-state="available"' in page
    assert 'data-state="disabled"' in page
    store.close()


def test_render_dashboard_server_row_marks_registry_disabled_and_hides_manual_controls():
    store = SqliteStore(":memory:")
    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    store.upsert_seat("claude", "work", "primary")
    store.set_seat_disabled("claude", "work", "primary", True)
    page = render_dashboard(store, config, datetime.now(timezone.utc))
    assert "state-disabled" in page
    assert "seat-registry" in page
    assert "registry-disabled — open seat detail to re-enable" in page
    assert 'data-state="available"' not in page
    assert 'data-state="exhausted"' not in page
    store.close()
