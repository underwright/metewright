from datetime import datetime, timedelta, timezone

from metewright.api import (
    fit_observation,
    fit_rank_adjustment,
    pick_document,
    reported_fit_summary,
    validate_fit_report,
)
from metewright.store import ObservationStore
from metewright.validation import validate_observation

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
HEAVY = {"context_tokens": 200000, "model_tier": "heavy", "features": ["tools"]}
CONFIG = {
    "schema_version": "metewright.config.v1",
    "seats": [
        {"provider": "claude", "account": "work", "seat": "alpha", "capabilities": HEAVY},
        {"provider": "claude", "account": "work", "seat": "beta", "capabilities": HEAVY},
        {"provider": "claude", "account": "work", "seat": "small", "capabilities": {"model_tier": "light"}},
    ],
}


def iso(value):
    return value.isoformat().replace("+00:00", "Z")


def seed(store):
    for seat in ("alpha", "beta", "small"):
        store.ingest(
            {
                "schema_version": "metewright.observation.v1",
                "observation_id": f"obs-{seat}",
                "idempotency_key": f"quota/{seat}",
                "identity": {"provider": "claude", "account": "work", "seat": seat, "observer": None},
                "provenance": {"kind": "probe", "source": "test"},
                "observed_at": iso(NOW),
                "stale_after": iso(NOW + timedelta(hours=1)),
                "signal": {
                    "type": "quota_usage",
                    "unit": "requests",
                    "window": {"kind": "rolling", "duration": "PT5H"},
                    "facts": {"used": 10, "limit": 100, "reset_at": None},
                },
            }
        )


def report_fit(store, seat, report):
    lease = store.issue_lease("claude", "work", seat, "h", None, 60, NOW, None)
    store.release_lease(lease["allocation_id"], NOW)
    observation = fit_observation(store.get_allocation(lease["allocation_id"], NOW), report, NOW)
    assert validate_observation(observation) == []
    store.ingest(observation)
    return observation


def ranked(document):
    return [item["identity"]["seat"] for item in document["candidates"]]


def test_fit_observation_carries_foreign_provenance():
    store = ObservationStore(":memory:")
    observation = report_fit(store, "beta", {"orchestrator": "omni", "outcome": "partial"})
    assert observation["provenance"]["kind"] == "inferred"
    assert observation["provenance"]["source"] == "orchestrator:omni"
    assert observation["identity"]["observer"] is None
    assert observation["signal"]["facts"]["fit"] == 0.5
    assert observation["signal"]["facts"]["allocation_id"].startswith("alloc-")


def test_positive_fit_reranks_equal_capability_peer_and_stale_is_ignored():
    store = ObservationStore(":memory:")
    seed(store)
    request = {"requirements": {"model_tier": "heavy"}}
    assert ranked(pick_document(store, CONFIG, request, NOW)) == ["alpha", "beta"]
    report_fit(
        store,
        "alpha",
        {"orchestrator": "omni", "outcome": "success", "observed_at": iso(NOW - timedelta(days=2)), "ttl_seconds": 60},
    )
    report_fit(store, "beta", {"orchestrator": "omni", "outcome": "success"})
    document = pick_document(store, CONFIG, request, NOW)
    assert ranked(document) == ["beta", "alpha"]
    alpha = document["candidates"][1]
    assert alpha["inference"]["reported_fit"]["stale_count"] == 1
    assert alpha["inference"]["reported_fit"]["rank_adjustment"] == 0
    assert "reported_fit" not in document["candidates"][0]["facts"]


def test_fit_never_bypasses_declared_capability_gate():
    store = ObservationStore(":memory:")
    seed(store)
    report_fit(store, "small", {"orchestrator": "omni", "outcome": "success"})
    document = pick_document(store, CONFIG, {"requirements": {"model_tier": "heavy"}}, NOW)
    assert "small" not in ranked(document)
    excluded = {item["identity"]["seat"]: item["reasons"] for item in document["excluded"]}
    assert "model_tier_below_requirement" in excluded["small"]


def test_summary_and_adjustment_bounds():
    assert fit_rank_adjustment(None) == 0.0
    assert fit_rank_adjustment(1.0) == 0.1
    assert fit_rank_adjustment(0.0) == -0.1
    assert reported_fit_summary([], NOW)["fit_score"] is None


def test_validate_fit_report_rejects_bad_input():
    assert validate_fit_report({"orchestrator": "o", "outcome": "success"}) == []
    assert validate_fit_report({"outcome": "success"})
    assert validate_fit_report({"orchestrator": "o", "outcome": "great"})
    assert validate_fit_report({"orchestrator": "o", "outcome": "success", "fit": True})
    assert validate_fit_report({"orchestrator": "o", "outcome": "success", "ttl_seconds": 0})
    assert validate_fit_report({"orchestrator": "o", "outcome": "success", "extra": 1})
