"""Scan-cache correctness invariants (gh-172).

The incremental scan cache must produce exactly what a fresh full scan would,
across hits, appends, backfilled mid-order inserts, and prune shrinkage.
"""

from metewright.evidence import ScanCache, scan_observations


def make_obs(index, ts, seat="s", node="n1", signal_type="seat_state", used=None):
    document = {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"o{index}",
        "idempotency_key": f"k{index}",
        "identity": {"provider": "p", "account": None, "seat": seat, "observer": {"node": node, "harness": "h"}},
        "provenance": {"kind": "probe", "source": "t"},
        "observed_at": ts,
        "stale_after": ts,
        "signal": {
            "type": signal_type,
            "unit": None,
            "window": None,
            "facts": {"state": "available", "reset_at": None},
        },
    }
    if signal_type == "quota_usage":
        document["signal"] = {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": 100, "reset_at": ts},
        }
    return document


def groups_of(scan):
    return {key: list(members) for key, members in scan.quota_groups.items()}


def latest_of(scan):
    return {key: row.observation["observation_id"] for key, row in scan.latest_by_key.items()}


def assert_same_scan(scan, fresh):
    assert len(scan.rows) == len(fresh.rows)
    assert groups_of(scan) == groups_of(fresh)
    assert latest_of(scan) == latest_of(fresh)
    assert scan.topology == fresh.topology
    assert scan.reset_times == fresh.reset_times
    assert [row.index for row in scan.rows] == list(range(len(fresh.rows)))


def base_rows():
    return [
        make_obs(1, "2026-12-01T00:00:00Z", signal_type="quota_usage", used=10),
        make_obs(2, "2026-12-01T01:00:00Z", signal_type="quota_usage", used=20),
    ]


def test_scan_cache_hit_returns_same_scan():
    cache = ScanCache()
    rows = base_rows()
    first = cache.scan_for(("p", None, "s"), rows)
    assert cache.scan_for(("p", None, "s"), rows) is first


def test_scan_cache_extension_matches_fresh_scan():
    cache = ScanCache()
    key = ("p", None, "s")
    rows = base_rows()
    cache.scan_for(key, rows)
    extended_rows = rows + [make_obs(3, "2026-12-01T02:00:00Z", signal_type="quota_usage", used=30)]
    scan = cache.scan_for(key, extended_rows)
    assert len(scan.rows) == 3
    assert_same_scan(scan, scan_observations(extended_rows))


def test_scan_cache_extension_preserves_series_ordering():
    cache = ScanCache()
    key = ("p", None, "s")
    rows = base_rows()
    cache.scan_for(key, rows)
    # Multiple appends across requests accumulate correctly.
    rows = rows + [make_obs(3, "2026-12-01T02:00:00Z", signal_type="quota_usage", used=30)]
    cache.scan_for(key, rows)
    rows = rows + [make_obs(4, "2026-12-01T03:00:00Z", signal_type="quota_usage", used=40)]
    scan = cache.scan_for(key, rows)
    assert_same_scan(scan, scan_observations(rows))
    series = list(scan.quota_groups.values())[0]
    assert [item["signal"]["facts"]["used"] for item in series] == [10, 20, 30, 40]


def test_scan_cache_cost_budget_extension_matches_fresh_scan():
    def budget(index, ts, spent):
        document = make_obs(index, ts, signal_type="seat_state")
        document["signal"] = {
            "type": "cost_budget",
            "unit": "usd",
            "window": {"kind": "billing_period", "duration": None},
            "facts": {"spent": spent, "cap": 100.0, "reset_at": "2026-12-31T00:00:00Z", "currency": "USD"},
        }
        return document

    cache = ScanCache()
    key = ("p", None, "s")
    rows = [budget(1, "2026-12-01T00:00:00Z", 10.0), budget(2, "2026-12-01T01:00:00Z", 20.0)]
    cache.scan_for(key, rows)
    rows = rows + [budget(3, "2026-12-01T02:00:00Z", 30.0)]
    scan = cache.scan_for(key, rows)
    assert_same_scan(scan, scan_observations(rows))
    series = list(scan.quota_groups.values())[0]
    assert [item["signal"]["facts"]["used"] for item in series] == [10.0, 20.0, 30.0]
    assert series[-1]["signal"]["facts"]["spent"] == 30.0
    assert series[-1]["signal"]["facts"]["cap"] == 100.0


def test_scan_cache_cost_budget_labels_keep_series_distinct():
    def budget(index, spent, label):
        document = make_obs(index, "2026-12-01T00:00:00Z", signal_type="seat_state")
        document["signal"] = {
            "type": "cost_budget",
            "unit": "usd",
            "window": {"kind": "billing_period", "duration": None},
            "facts": {
                "spent": spent,
                "cap": 100.0,
                "reset_at": "2026-12-31T00:00:00Z",
                "currency": "USD",
                "label": label,
            },
        }
        return document

    scan = scan_observations([budget(1, 10.0, "team_cycle"), budget(2, 20.0, "org_cycle")])

    assert len(scan.quota_groups) == 2
    assert len(scan.latest_by_key) == 2


def test_scan_cache_rebuilds_on_backfilled_mid_insert():
    cache = ScanCache()
    key = ("p", None, "s")
    rows = base_rows() + [make_obs(3, "2026-12-01T02:00:00Z", signal_type="quota_usage", used=30)]
    cached = cache.scan_for(key, rows)
    # A backfilled row lands mid-ordering: the cache must not append-extend.
    backfilled = make_obs(99, "2026-12-01T01:30:00Z", signal_type="quota_usage", used=25)
    rows = [rows[0], backfilled, rows[1], rows[2]]
    scan = cache.scan_for(key, rows)
    assert scan is not cached
    assert len(scan.rows) == 4
    assert_same_scan(scan, scan_observations(rows))


def test_scan_cache_rebuilds_on_shrink():
    cache = ScanCache()
    key = ("p", None, "s")
    rows = base_rows()
    cache.scan_for(key, rows)
    pruned = rows[1:]
    scan = cache.scan_for(key, pruned)
    assert len(scan.rows) == 1
    assert_same_scan(scan, scan_observations(pruned))


def test_scan_cache_rebuilds_when_row_objects_change():
    """Payload-cache eviction or a different store re-decodes rows as new
    objects: identity sentinels fail and the scan rebuilds — always correct."""
    cache = ScanCache()
    key = ("p", None, "s")
    rows = base_rows()
    cache.scan_for(key, rows)
    redecoded = [dict(row) for row in rows]
    scan = cache.scan_for(key, redecoded)
    assert_same_scan(scan, scan_observations(redecoded))


def test_scan_cache_empty_rows():
    cache = ScanCache()
    scan = cache.scan_for(("p", None, "s"), [])
    assert scan.rows == []
    assert scan.topology == []


def test_scan_extension_through_live_store_ingest(tmp_path):
    """End-to-end: rows ingested between status computations extend the cached
    scan, and the document derived through the extension path is byte-identical
    to a fresh scan of the same rows."""
    import json

    from metewright.derive import snapshot_document, utc_now
    from metewright.service import _SCAN_CACHE, status_document
    from metewright.store import SqliteStore

    store = SqliteStore(str(tmp_path / "t.db"))
    key = ("p", None, "s")

    def make(index, ts, used):
        return {
            "schema_version": "metewright.observation.v1",
            "observation_id": f"o{index}",
            "idempotency_key": f"k{index}",
            "identity": {"provider": "p", "account": None, "seat": "s", "observer": {"node": "n", "harness": "h"}},
            "provenance": {"kind": "probe", "source": "t"},
            "observed_at": ts,
            "stale_after": "2027-01-01T00:00:00Z",
            "signal": {
                "type": "quota_usage",
                "unit": "requests",
                "window": {"kind": "rolling", "duration": "PT5H"},
                "facts": {"used": used, "limit": 100, "reset_at": "2026-12-02T00:00:00Z"},
            },
        }

    for index in range(1, 5):
        store.ingest(make(index, f"2026-12-01T0{index}:00:00Z", index * 10))
    status_document(store, {})
    for index in range(5, 9):
        store.ingest(make(index, f"2026-12-01T1{index - 4}:30:00Z", index * 10))

    rows = store.observations_for_identity("p", None, "s")
    now = utc_now()
    reference = snapshot_document(key, rows, now)
    extended = snapshot_document(key, rows, now, _scan=_SCAN_CACHE.scan_for(key, rows))
    assert json.dumps(reference, sort_keys=True) == json.dumps(extended, sort_keys=True)


def test_scan_latest_same_timestamp_prefers_higher_provenance_authority():
    ts = "2026-12-01T00:00:00Z"
    official = make_obs(1, ts, signal_type="quota_usage", used=80)
    official["observation_id"] = "official"
    official["provenance"]["kind"] = "official-api"
    probe = make_obs(2, ts, signal_type="quota_usage", used=20)
    probe["observation_id"] = "probe-later-row"

    scan = scan_observations([official, probe])
    key = next(iter(scan.latest_by_key))
    assert scan.latest_by_key[key].observation["observation_id"] == "official"

    cache = ScanCache()
    cache.scan_for(("p", None, "s"), [probe])
    extended = cache.scan_for(("p", None, "s"), [probe, official])
    assert extended.latest_by_key[key].observation["observation_id"] == "official"
    assert_same_scan(extended, scan_observations([probe, official]))

    authoritative_first = ScanCache()
    authoritative_first.scan_for(("p", None, "s"), [official])
    extended = authoritative_first.scan_for(("p", None, "s"), [official, probe])
    assert extended.latest_by_key[key].observation["observation_id"] == "official"
    assert_same_scan(extended, scan_observations([official, probe]))
