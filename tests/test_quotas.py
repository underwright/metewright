def test_quota_lines_reports_every_window(tmp_path):
    """gh-59: a seat with N quota windows emits N rows with window labels."""
    import json

    from metewright.cli import _quota_lines
    from metewright.store import ObservationStore

    store = ObservationStore(tmp_path / "mw.db")
    base = json.loads(open("examples/observations/valid-quota-usage.json").read())
    obs1 = dict(base)
    obs2 = json.loads(json.dumps(base))
    obs2["observation_id"] = "obs-w2"
    obs2["idempotency_key"] = "k2"
    obs2["signal"] = dict(obs2["signal"])
    obs2["signal"]["window"] = {"kind": "rolling", "duration": "P7D"}
    obs2["signal"]["facts"] = {"used": 10, "limit": 100, "reset_at": "2026-12-14T00:00:00Z", "limit_kind": "weekly_all"}
    obs1["signal"]["facts"] = dict(obs1["signal"]["facts"], limit_kind="session")
    store.ingest(obs1)
    store.ingest(obs2)

    doc = _quota_lines(store, {"seats": []})
    rows = [r for r in doc["seats"] if r["seat"].startswith("claude")]
    assert len(rows) == 2
    labels = sorted(r["window"] for r in rows)
    assert labels == ["P7D/weekly_all", "PT5H/session"]


def test_quota_lines_fallback_single_row(tmp_path):
    from metewright.cli import _quota_lines
    from metewright.store import ObservationStore

    store = ObservationStore(tmp_path / "mw.db")
    doc = _quota_lines(store, {"seats": [{"provider": "ghost", "seat": "s"}]})
    ghost = [r for r in doc["seats"] if r["seat"].startswith("ghost")]
    assert len(ghost) == 1 and ghost[0]["window"] == "-" and ghost[0]["quota"] == "-"
