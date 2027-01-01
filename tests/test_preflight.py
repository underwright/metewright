from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from metewright.preflight import demand_bounds, preflight_document, validate_preflight_request
from metewright.source_trust import trust_for_probe as matrix_trust_for_probe
from metewright.store import SqliteStore

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def iso(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def demand(amount=10, unit="requests", capacity=None, tier="medium"):
    requirements = {"model_tier": tier, "effort": {"unit": unit, "amount": amount}}
    if capacity:
        requirements["capacity"] = capacity
    return {
        "schema_version": "metewright.demand.v1",
        "demand_id": "d-1",
        "idempotency_key": "idem-1",
        "consumer": "unit-test",
        "issued_at": iso(NOW - timedelta(seconds=1)),
        "requirements": requirements,
    }


def request(document, candidates=None, mode="strict", policy=None):
    result = {
        "schema_version": "metewright.preflight-request.v1",
        "mode": mode,
        "demand": document,
    }
    if candidates is not None:
        result["candidates"] = candidates
    if policy is not None:
        result["policy"] = policy
    return result


def candidate(seat="seat-a"):
    return {"provider": "synthetic", "account": "acct", "seat": seat}


def observation(
    obs_id, signal, *, seat="seat-a", observed=None, stale=None, source="opencode-usage-probe", kind="probe"
):
    observed = observed or NOW - timedelta(minutes=1)
    stale = stale or NOW + timedelta(minutes=10)
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": obs_id,
        "idempotency_key": obs_id,
        "identity": {
            "provider": "synthetic",
            "account": "acct",
            "seat": seat,
            "observer": {"node": "node-a", "harness": "synthetic-cli"},
        },
        "provenance": {"kind": kind, "source": source},
        "observed_at": iso(observed),
        "stale_after": iso(stale),
        "signal": signal,
    }


def quota(
    obs_id,
    used,
    limit,
    *,
    seat="seat-a",
    duration="PT5H",
    observed=None,
    stale=None,
    reset=None,
    source="opencode-usage-probe",
    kind="probe",
):
    return observation(
        obs_id,
        {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": duration},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset or NOW + timedelta(hours=2))},
        },
        seat=seat,
        observed=observed,
        stale=stale,
        source=source,
        kind=kind,
    )


def store_with_seat(seat="seat-a", capabilities=None):
    store = SqliteStore(":memory:")
    store.upsert_seat(
        "synthetic",
        "acct",
        seat,
        capabilities=capabilities or {"model_tier": "heavy", "context_tokens": 100000, "max_concurrency": 2},
    )
    return store


def broad_synthetic_trust(probe):
    trust = matrix_trust_for_probe(probe)
    if probe == "opencode-usage-probe" and trust is not None:
        trust = {**trust, "scopes": [*trust["scopes"], "rate-limit", "budget", "concurrency"]}
    return trust


def evaluate(store, doc, seat="seat-a", mode="strict", policy=None):
    req = request(doc, [candidate(seat)], mode=mode, policy=policy)
    assert validate_preflight_request(req) == []
    return preflight_document(store, {"seats": []}, req, NOW)


def first(result):
    return result["candidates"][0]


def test_validate_preflight_request_rejects_out_of_scope_conflict_and_duplicates():
    bad = demand()
    bad["requirements"]["effort"] = {"unit": "smoots", "amount": 1}
    errors = validate_preflight_request(request(bad))
    assert any("not one of" in error or "outside the preflight capacity unit scope" in error for error in errors)

    conflict = demand(10, capacity={"subscription": {"unit": "requests", "amount": 11}})
    errors = validate_preflight_request(request(conflict))
    assert any("effort conflicts" in error for error in errors)

    errors = validate_preflight_request(request(demand(), [candidate(), candidate()]))
    assert any("duplicates a candidate" in error for error in errors)


def test_empty_candidate_universe_is_unknown_not_disabled():
    store = SqliteStore(":memory:")
    result = preflight_document(store, {"seats": []}, request(demand()), NOW)
    assert result["outcome"] == "UNKNOWN"
    assert result["summary"]["candidate_count"] == 0
    store.close()


def test_demand_bounds_effort_usd_maps_to_budget():
    bounds, errors = demand_bounds(demand(3, "usd"))
    assert errors == []
    assert bounds["subscription"] is None
    assert bounds["budget"] == {"unit": "usd", "amount": 3}


def test_positive_strict_available_is_deterministic_and_evidence_referenced():
    store = store_with_seat()
    store.ingest(quota("q-1", 20, 100))
    doc = demand(10, capacity={"subscription": {"unit": "requests", "amount": 10}, "concurrency": {"sessions": 1}})
    first_result = evaluate(store, doc)
    second_result = evaluate(store, doc)
    assert first_result["outcome"] == "AVAILABLE"
    assert first_result["decision_id"] == second_result["decision_id"]
    row = first(first_result)
    assert row["dispatch_allowed"] is True
    assert row["rank"] == 1
    assert row["resource"]["resource_key"].startswith("respool-")
    assert {ref["observation_id"] for ref in row["evidence_refs"] if ref["kind"] == "observation"} == {"q-1"}
    subscription = next(item for item in row["constraints"] if item["class"] == "subscription")
    assert subscription["observed_remaining"] == 80
    assert subscription["headroom"] == 80
    store.close()


def test_stale_and_missing_evidence_are_unknown_in_strict_mode():
    store = store_with_seat()
    store.ingest(quota("stale-1", 20, 100, observed=NOW - timedelta(hours=2), stale=NOW - timedelta(minutes=1)))
    result = evaluate(store, demand())
    assert first(result)["outcome"] == "UNKNOWN"
    assert "capacity_evidence_stale" in first(result)["reason_codes"]

    empty = store_with_seat()
    result = evaluate(empty, demand())
    assert first(result)["outcome"] == "UNKNOWN"
    assert "capacity_evidence_missing" in first(result)["reason_codes"]
    store.close()
    empty.close()


def test_fresh_non_strict_probe_is_unknown_strict_but_usable_advisory():
    store = store_with_seat()
    store.ingest(quota("manual-1", 20, 100, source="operator", kind="manual"))
    strict = evaluate(store, demand(), mode="strict")
    assert first(strict)["outcome"] == "UNKNOWN"
    assert "strict_evidence_ineligible" in first(strict)["reason_codes"]
    advisory = evaluate(store, demand(), mode="advisory")
    assert first(advisory)["outcome"] == "AVAILABLE"
    store.close()


def test_disabled_seat_and_capability_mismatch_are_boundary_outcomes():
    store = store_with_seat(seat="disabled")
    store.set_seat_disabled("synthetic", "acct", "disabled", True)
    store.ingest(quota("fresh-disabled", 0, 100, seat="disabled"))
    result = evaluate(store, demand(), seat="disabled")
    assert first(result)["outcome"] == "DISABLED"
    assert first(result)["reason_codes"] == ["seat_disabled"]

    capable = store_with_seat(seat="light", capabilities={"model_tier": "light", "context_tokens": 10})
    capable.ingest(quota("light-q", 0, 100, seat="light"))
    result = evaluate(capable, demand(tier="heavy"), seat="light")
    assert first(result)["outcome"] == "INELIGIBLE"
    assert "model_tier_below_requirement" in first(result)["reason_codes"]
    store.close()
    capable.close()


def test_overlapping_windows_constrain_and_name_blocking_window():
    store = store_with_seat()
    store.ingest(quota("short", 95, 100, duration="PT5H"))
    store.ingest(quota("long", 100, 1000, duration="P7D"))
    result = evaluate(store, demand(10))
    row = first(result)
    assert row["outcome"] == "CONSTRAINED"
    short = next(item for item in row["constraints"] if item.get("window", {}).get("duration") == "PT5H")
    assert short["reason_codes"] == ["insufficient_headroom"]
    assert short["resource"]["pool_id"]
    store.close()


def test_zero_capacity_with_future_reset_is_wait_capacity():
    store = store_with_seat()
    store.ingest(quota("empty", 100, 100))
    result = evaluate(store, demand(10))
    assert first(result)["outcome"] == "WAIT_CAPACITY"
    store.close()


def test_active_reservation_subtracts_only_unreflected_consumption():
    store = store_with_seat()
    store.ingest(quota("before", 50, 100, observed=NOW - timedelta(minutes=3)))
    lease = store.issue_lease(
        "synthetic", "acct", "seat-a", None, {"unit": "requests", "amount": 20}, 300, NOW - timedelta(minutes=2), 50
    )
    reported = (NOW - timedelta(minutes=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    store.record_consumption(lease["allocation_id"], {"unit": "requests", "amount": 10, "reported_at": reported})
    store.ingest(quota("after", 60, 100, observed=NOW - timedelta(seconds=30)))

    available = evaluate(store, demand(25))
    row = first(available)
    assert row["outcome"] == "AVAILABLE"
    constraint = next(item for item in row["constraints"] if item["class"] == "subscription")
    assert constraint["observed_remaining"] == 40
    assert constraint["active_reservations"] == 10
    assert constraint["headroom"] == 30

    constrained = evaluate(store, demand(35))
    assert first(constrained)["outcome"] == "CONSTRAINED"
    store.close()


def test_unquantified_reservation_and_safety_margin_are_conservative():
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.issue_lease("synthetic", "acct", "seat-a", None, None, 300, NOW, 100)
    result = evaluate(store, demand(10))
    assert first(result)["outcome"] == "UNKNOWN"
    assert "active_unquantified_lease_reservation" in first(result)["reason_codes"]
    store.close()

    margin_store = store_with_seat()
    margin_store.ingest(quota("q", 70, 100))
    policy = {"safety_margins": [{"unit": "requests", "amount": 25}]}
    result = evaluate(margin_store, demand(10), policy=policy)
    constraint = next(item for item in first(result)["constraints"] if item["class"] == "subscription")
    assert constraint["safety_margin"] == 25
    assert constraint["headroom"] == 5
    assert first(result)["outcome"] == "CONSTRAINED"
    margin_store.close()


def test_rate_budget_concurrency_and_compute_classes_compose():
    rate = {
        "type": "rate_limit",
        "unit": "requests",
        "window": {"kind": "rolling", "duration": "PT1M"},
        "facts": {"limit": 60, "remaining": 5, "reset_at": iso(NOW + timedelta(minutes=1))},
    }
    budget = {
        "type": "cost_budget",
        "unit": "usd",
        "window": {"kind": "billing_period", "duration": "P1M"},
        "facts": {"spent": 10, "cap": 100, "currency": "USD", "reset_at": iso(NOW + timedelta(days=10))},
    }
    compute = {
        "type": "local_compute",
        "unit": "bytes",
        "window": None,
        "facts": {"free_vram_bytes": 16 * 1024**3, "free_mem_bytes": 32 * 1024**3},
    }
    capacity = {
        "subscription": {"unit": "requests", "amount": 10},
        "rate": {"unit": "requests", "amount": 10},
        "budget": {"unit": "usd", "amount": 20},
        "concurrency": {"sessions": 1},
        "local_compute": {"min_vram_bytes": 8 * 1024**3},
    }
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.ingest(observation("rate", rate))
    store.ingest(observation("budget", budget))
    store.ingest(observation("compute", compute, source="local-compute-probe"))
    with patch("metewright.preflight.trust_for_probe", side_effect=broad_synthetic_trust):
        result = evaluate(store, demand(10, capacity=capacity))
    row = first(result)
    assert row["outcome"] == "CONSTRAINED"
    assert "rate_headroom_insufficient" in row["reason_codes"]
    classes = {item["class"]: item for item in row["constraints"]}
    assert classes["budget"]["fits"] is True
    assert classes["concurrency"]["fits"] is True
    assert classes["local_compute"]["fits"] is True

    capacity["rate"]["amount"] = 5
    with patch("metewright.preflight.trust_for_probe", side_effect=broad_synthetic_trust):
        result = evaluate(store, demand(10, capacity=capacity))
    assert first(result)["outcome"] == "AVAILABLE"
    store.close()


def test_rate_window_respects_active_reservations_and_safety_margin():
    rate = {
        "type": "rate_limit",
        "unit": "requests",
        "window": {"kind": "rolling", "duration": "PT1M"},
        "facts": {"limit": 60, "remaining": 10, "reset_at": iso(NOW + timedelta(minutes=1))},
    }
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.ingest(observation("rate", rate))
    store.issue_lease(
        "synthetic", "acct", "seat-a", None, {"unit": "requests", "amount": 4}, 300, NOW - timedelta(minutes=1), 100
    )
    capacity = {"rate": {"unit": "requests", "amount": 5}}
    policy = {"safety_margins": [{"unit": "requests", "amount": 1}]}
    with patch("metewright.preflight.trust_for_probe", side_effect=broad_synthetic_trust):
        result = evaluate(store, demand(1, capacity=capacity), policy=policy)
    constraint = next(item for item in first(result)["constraints"] if item["class"] == "rate")
    assert constraint["observed_remaining"] == 10
    assert constraint["active_reservations"] == 4
    assert constraint["safety_margin"] == 1
    assert constraint["headroom"] == 5
    assert first(result)["outcome"] == "AVAILABLE"

    capacity["rate"]["amount"] = 6
    with patch("metewright.preflight.trust_for_probe", side_effect=broad_synthetic_trust):
        result = evaluate(store, demand(1, capacity=capacity), policy=policy)
    assert first(result)["outcome"] == "CONSTRAINED"
    assert "rate_headroom_insufficient" in first(result)["reason_codes"]
    store.close()


def test_concurrency_ceiling_and_compute_shortfall():
    store = store_with_seat(capabilities={"model_tier": "heavy", "max_concurrency": 1})
    store.ingest(quota("q", 0, 100))
    capacity = {
        "subscription": {"unit": "requests", "amount": 1},
        "concurrency": {"sessions": 2},
        "local_compute": {"min_vram_bytes": 8 * 1024**3},
    }
    result = evaluate(store, demand(1, capacity=capacity))
    row = first(result)
    assert row["outcome"] == "UNKNOWN"  # no local-compute evidence at all
    assert "concurrency_headroom_insufficient" in row["reason_codes"]
    assert "compute_signal_missing_or_stale" in row["reason_codes"]
    store.close()


def test_unknown_never_outranks_available_and_only_available_is_ranked():
    store = store_with_seat(seat="fit")
    store.upsert_seat("synthetic", "acct", "unknown", capabilities={"model_tier": "heavy", "max_concurrency": 1})
    store.ingest(quota("q", 0, 100, seat="fit"))
    doc = request(demand(), [candidate("unknown"), candidate("fit")])
    result = preflight_document(store, {"seats": []}, doc, NOW)
    assert [row["identity"]["seat"] for row in result["candidates"]] == ["fit", "unknown"]
    assert result["candidates"][0]["rank"] == 1
    assert "rank" not in result["candidates"][1]
    store.close()


def test_preflight_request_validation_rejects_malformed_envelope_and_policy_shapes():
    assert validate_preflight_request(None) == ["preflight request must be an object"]

    bad = request(demand())
    bad.update(
        {
            "schema_version": "wrong",
            "mode": "maybe",
            "extra": True,
            "candidates": [],
            "constraints": "bad",
            "policy": "bad",
        }
    )
    errors = validate_preflight_request(bad)
    assert any("unknown preflight request field" in error for error in errors)
    assert any("schema_version" in error for error in errors)
    assert any("mode must be" in error for error in errors)
    assert any("non-empty array" in error for error in errors)
    assert any("constraints must be an object" in error for error in errors)
    assert any("policy must be an object" in error for error in errors)

    explicit_nulls = request(demand())
    explicit_nulls.update({"candidates": None, "constraints": None, "policy": None})
    errors = validate_preflight_request(explicit_nulls)
    assert any("candidates must be a non-empty array" in error for error in errors)
    assert any("constraints must be an object" in error for error in errors)
    assert any("policy must be an object" in error for error in errors)

    bad = request(None, candidates=["x", {"provider": "", "account": 3, "seat": "", "extra": 1}])
    bad["constraints"] = {"providers": ["synthetic", "synthetic"], "unknown": True}
    bad["policy"] = {"safety_margins": "bad", "unknown": True}
    errors = validate_preflight_request(bad)
    assert any("demand is required" in error for error in errors)
    assert any("candidates[0] must be an object" in error for error in errors)
    assert any("candidates[1].provider" in error for error in errors)
    assert any("candidates[1].seat" in error for error in errors)
    assert any("candidates[1].account" in error for error in errors)
    empty_account = request(demand(), [{"provider": "synthetic", "account": "", "seat": "seat-a"}])
    assert any(
        "account must be a non-empty string or null" in error for error in validate_preflight_request(empty_account)
    )
    assert any("unknown constraints field" in error for error in errors)
    assert any("duplicate-free" in error for error in errors)
    assert any("unknown policy field" in error for error in errors)
    assert any("safety_margins must be an array" in error for error in errors)

    bad = request(demand())
    bad["policy"] = {"safety_margins": [{"unit": "requests", "amount": -1, "extra": True}]}
    errors = validate_preflight_request(bad)
    assert any("exactly unit and amount" in error for error in errors)
    assert any("non-negative finite number" in error for error in errors)


def test_demand_bounds_rejects_malformed_capacity_shapes():
    doc = demand()
    doc["requirements"]["capacity"] = {
        "subscription": "bad",
        "rate": {"unit": "credits", "amount": 1},
        "concurrency": {"sessions": True},
        "local_compute": "bad",
    }
    _bounds, errors = demand_bounds(doc)
    assert any("subscription must be an object" in error for error in errors)
    assert any("rate.unit is outside" in error for error in errors)
    assert any("concurrency.sessions" in error for error in errors)
    assert any("local_compute must be an object" in error for error in errors)

    doc = demand()
    doc["requirements"]["effort"] = "bad"
    doc["requirements"]["capacity"] = "bad"
    _bounds, errors = demand_bounds(doc)
    assert any("effort must be an object" in error for error in errors)
    assert any("capacity must be an object" in error for error in errors)

    doc = demand()
    doc["requirements"]["capacity"] = {
        "subscription": {"unit": "requests", "amount": float("nan")},
        "concurrency": "bad",
        "local_compute": {"min_vram_bytes": 0, "min_mem_bytes": 1024},
    }
    bounds, errors = demand_bounds(doc)
    assert any("non-negative finite number" in error for error in errors)
    assert any("concurrency.sessions" in error for error in errors)
    assert any("min_vram_bytes" in error for error in errors)
    assert bounds["local_compute"] == {"min_mem_bytes": 1024}


def credit(obs_id, remaining, *, seat="seat-a"):
    return observation(
        obs_id,
        {
            "type": "credit_balance",
            "unit": "credits",
            "window": None,
            "facts": {"remaining": remaining, "pool": "credits"},
        },
        seat=seat,
    )


def test_credit_balance_evidence_supports_credit_demand():
    store = store_with_seat()
    store.ingest(credit("credit-1", 50))
    result = evaluate(store, demand(20, "credits"))
    row = first(result)
    assert row["outcome"] == "AVAILABLE"
    constraint = next(item for item in row["constraints"] if item["class"] == "subscription")
    assert constraint["observed_remaining"] == 50
    assert constraint["evidence_ref"] == "credit-1"
    store.close()


def health(obs_id, *, source="opencode-usage-probe", observed=None, error_class="provider_error"):
    observed = observed or NOW - timedelta(seconds=30)
    return observation(
        obs_id,
        {
            "type": "collector_health",
            "unit": None,
            "window": None,
            "facts": {
                "probe": source,
                "probe_version": "0.1.0",
                "status": "error",
                "error_class": error_class,
                "cost_class": "non-generative",
                "duration_ms": 1,
                "detail": "synthetic adapter failure",
            },
        },
        observed=observed,
        source=source,
    )


def test_adapter_failure_degrades_prior_green_until_post_failure_refresh():
    store = store_with_seat()
    store.ingest(quota("before-failure", 0, 100, observed=NOW - timedelta(minutes=3)))
    store.ingest(health("failure", observed=NOW - timedelta(minutes=1)))
    result = evaluate(store, demand(10))
    assert first(result)["outcome"] == "UNKNOWN"
    assert "collector_evidence_degraded" in first(result)["reason_codes"]

    store.ingest(quota("after-failure", 0, 100, observed=NOW - timedelta(seconds=10)))
    result = evaluate(store, demand(10))
    assert first(result)["outcome"] == "AVAILABLE"
    store.close()


def concurrency_signal(obs_id, active, limit, *, source="opencode-usage-probe", kind="probe"):
    return observation(
        obs_id,
        {
            "type": "concurrency",
            "unit": "sessions",
            "window": None,
            "facts": {"active": active, "limit": limit},
        },
        source=source,
        kind=kind,
    )


def test_concurrency_uses_evidence_refs_and_strict_source_trust():
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.ingest(concurrency_signal("manual-concurrency", 0, 1, source="operator", kind="manual"))
    strict = evaluate(store, demand(1, capacity={"concurrency": {"sessions": 1}}))
    row = first(strict)
    constraint = next(item for item in row["constraints"] if item["class"] == "concurrency")
    assert row["outcome"] == "UNKNOWN"
    assert constraint["evidence_ref"] == "manual-concurrency"
    assert "strict_evidence_ineligible" in constraint["reason_codes"]
    assert row["freshness"]["evidence_count"] >= 1

    advisory = evaluate(store, demand(1, capacity={"concurrency": {"sessions": 1}}), mode="advisory")
    assert first(advisory)["outcome"] == "AVAILABLE"
    store.close()


def test_rate_missing_and_incomplete_metered_reading_are_unknown():
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    doc = demand(1, capacity={"rate": {"unit": "requests", "amount": 1}})
    result = evaluate(store, doc)
    assert "rate_evidence_missing" in first(result)["reason_codes"]

    incomplete = quota("incomplete", 10, 100, observed=NOW)
    incomplete["signal"]["facts"] = {"used": 10}
    store.ingest(incomplete)
    result = evaluate(store, demand(10))
    assert "capacity_reading_incomplete" in first(result)["reason_codes"]
    store.close()


def test_compute_below_requirement_is_constrained_not_unknown():
    compute = {
        "type": "local_compute",
        "unit": "bytes",
        "window": None,
        "facts": {"free_vram_bytes": 4 * 1024**3, "free_mem_bytes": 32 * 1024**3},
    }
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.ingest(observation("compute-low", compute, source="local-compute-probe"))
    capacity = {
        "subscription": {"unit": "requests", "amount": 1},
        "concurrency": {"sessions": 1},
        "local_compute": {"min_vram_bytes": 8 * 1024**3},
    }
    result = evaluate(store, demand(1, capacity=capacity))
    row = first(result)
    assert row["outcome"] == "CONSTRAINED"
    assert "free_vram_bytes_below_requirement" in row["reason_codes"]
    store.close()


def test_exclude_unknown_policy_turns_unknown_into_ineligible():
    store = store_with_seat()
    doc = demand()
    doc["requirements"]["policy"] = {"exclude_unknown": True}
    result = evaluate(store, doc)
    assert first(result)["outcome"] == "INELIGIBLE"
    assert "state_unknown_excluded_by_policy" in first(result)["reason_codes"]
    store.close()


def test_provider_constraint_is_an_ineligible_boundary():
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    req = request(demand(), [candidate()])
    req["constraints"] = {"providers": ["other"]}
    assert validate_preflight_request(req) == []
    result = preflight_document(store, {"seats": []}, req, NOW)
    assert first(result)["outcome"] == "INELIGIBLE"
    assert "provider_excluded_by_constraint" in first(result)["reason_codes"]
    store.close()


def test_strict_matrix_scope_is_capacity_class_specific():
    rate = {
        "type": "rate_limit",
        "unit": "requests",
        "window": {"kind": "rolling", "duration": "PT1M"},
        "facts": {"limit": 60, "remaining": 50, "reset_at": iso(NOW + timedelta(minutes=1))},
    }
    store = store_with_seat()
    store.ingest(quota("q", 0, 100))
    store.ingest(observation("rate-unscoped", rate))
    doc = demand(1, capacity={"rate": {"unit": "requests", "amount": 1}})
    result = evaluate(store, doc)
    row = first(result)
    constraint = next(item for item in row["constraints"] if item["class"] == "rate")
    assert row["outcome"] == "UNKNOWN"
    assert "strict_evidence_ineligible" in constraint["reason_codes"]
    store.close()


def test_conflicting_same_scope_numeric_evidence_is_unknown_in_strict_mode():
    store = store_with_seat()
    first_reading = quota("conflict-a", 10, 100, observed=NOW - timedelta(minutes=1))
    second_reading = quota("conflict-b", 20, 100, observed=NOW - timedelta(minutes=1))
    store.ingest(first_reading)
    store.ingest(second_reading)
    result = evaluate(store, demand(10))
    row = first(result)
    assert row["outcome"] == "UNKNOWN"
    assert "conflicting_capacity_evidence" in row["reason_codes"]
    store.close()


def test_shared_canonical_pool_uses_one_resource_and_cross_alias_reservations():
    store = store_with_seat(seat="alias-a")
    store.upsert_seat(
        "synthetic",
        "acct",
        "alias-b",
        capabilities={"model_tier": "heavy", "context_tokens": 100000, "max_concurrency": 2},
    )
    entitlements = store.portfolio_entitlements()
    assert len(entitlements) == 2
    for entitlement in entitlements:
        entitlement["pools"][0]["pool_id"] = "pool-shared"
        store.upsert_portfolio_entitlement(entitlement)

    store.ingest(quota("shared-q", 20, 100, seat="alias-a"))
    store.issue_lease(
        "synthetic", "acct", "alias-b", None, {"unit": "requests", "amount": 20}, 300, NOW - timedelta(minutes=1), 100
    )
    req = request(demand(50), [candidate("alias-a"), candidate("alias-b")])
    result = preflight_document(store, {"seats": []}, req, NOW)
    assert len(result["candidates"]) == 2
    resource_keys = {row["resource"]["resource_key"] for row in result["candidates"]}
    assert len(resource_keys) == 1
    for row in result["candidates"]:
        subscription = next(item for item in row["constraints"] if item["class"] == "subscription")
        assert subscription["observed_remaining"] == 80
        assert subscription["active_reservations"] == 20
        assert subscription["headroom"] == 60
        assert row["outcome"] == "AVAILABLE"
    constrained = preflight_document(store, {"seats": []}, request(demand(70), req["candidates"]), NOW)
    assert {row["outcome"] for row in constrained["candidates"]} == {"CONSTRAINED"}
    store.close()


def test_local_compute_evidence_does_not_cross_shared_subscription_pool():
    store = store_with_seat(seat="alias-a")
    store.upsert_seat(
        "synthetic",
        "acct",
        "alias-b",
        capabilities={"model_tier": "heavy", "context_tokens": 100000, "max_concurrency": 2},
    )
    for entitlement in store.portfolio_entitlements():
        entitlement["pools"][0]["pool_id"] = "pool-shared"
        store.upsert_portfolio_entitlement(entitlement)
    store.ingest(quota("shared-q-compute", 0, 100, seat="alias-a"))
    compute = {
        "type": "local_compute",
        "unit": "bytes",
        "window": None,
        "facts": {"free_vram_bytes": 16 * 1024**3, "free_mem_bytes": 32 * 1024**3},
    }
    store.ingest(observation("compute-a", compute, seat="alias-a", source="local-compute-probe"))
    capacity = {
        "subscription": {"unit": "requests", "amount": 1},
        "concurrency": {"sessions": 1},
        "local_compute": {"min_vram_bytes": 8 * 1024**3},
    }
    req = request(demand(1, capacity=capacity), [candidate("alias-a"), candidate("alias-b")])
    result = preflight_document(store, {"seats": []}, req, NOW)
    outcomes = {row["identity"]["seat"]: row["outcome"] for row in result["candidates"]}
    assert outcomes == {"alias-a": "AVAILABLE", "alias-b": "UNKNOWN"}
    alias_b = next(row for row in result["candidates"] if row["identity"]["seat"] == "alias-b")
    assert "compute_signal_missing_or_stale" in alias_b["reason_codes"]
    store.close()
