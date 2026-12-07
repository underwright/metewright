"""Alert-transition unit tests (gh-69)."""

from metewright.alerts import classify_transition, resolve_alerts


def test_classify_alert_states():
    assert classify_transition("available", "expired") == "expired"
    assert classify_transition("unknown", "exhausted") == "exhausted"
    assert classify_transition("available", "disabled") == "disabled"


def test_classify_recovery():
    assert classify_transition("expired", "available") == "recovered"
    assert classify_transition("exhausted", "available") == "recovered"
    assert classify_transition("unknown", "available") is None


def test_classify_no_transition():
    assert classify_transition("expired", "expired") is None
    assert classify_transition("available", "available") is None
    assert classify_transition("available", "unknown") is None
    assert classify_transition(None, "expired") is None


def test_resolve_alerts_defaults_off():
    assert resolve_alerts({}) is None
    assert resolve_alerts({"seats": []}) is None


def test_resolve_alerts_defaults():
    alerts = resolve_alerts({"alerts": {}})
    assert alerts["sinks"] == ["log"]
    assert set(alerts["transitions"]) == {"expired", "exhausted", "disabled", "recovered"}
    assert alerts["cooldown_seconds"] == 900


def test_resolve_alerts_seat_override():
    config = {"alerts": {"sinks": ["log"], "cooldown_seconds": 60}}
    seat = {"alerts": {"sinks": ["webhook"], "webhook": {"url": "http://127.0.0.1/x"}}}
    alerts = resolve_alerts(config, seat)
    assert alerts["sinks"] == ["webhook"]
    assert alerts["cooldown_seconds"] == 60
    assert alerts["webhook"]["url"] == "http://127.0.0.1/x"


def test_resolve_alerts_filters_unknown_sinks():
    alerts = resolve_alerts({"alerts": {"sinks": ["pager", "log"]}})
    assert alerts["sinks"] == ["log"]
