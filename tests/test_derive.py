from __future__ import annotations

import json
from pathlib import Path

from metewright.derive import (
    availability_projection,
    capacity_signal_key,
    credit_state,
    derive_state,
    freshness_document,
    latest_capacity_signals,
    parse_time,
    quota_windows_document,
    snapshot_document,
)

ROOT = Path(__file__).resolve().parents[1]


def obs(signal_type, facts, observed_at="2026-12-05T00:00:00Z", stale_after="2026-12-05T01:00:00Z"):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"o-{signal_type}-{observed_at}",
        "idempotency_key": f"k-{signal_type}-{observed_at}-{facts}",
        "observed_at": observed_at,
        "stale_after": stale_after,
        "identity": {"provider": "p", "account": "a", "seat": "s"},
        "provenance": {"kind": "probe", "source": "test", "confidence": 1.0},
        "signal": {"type": signal_type, "facts": facts},
    }


def test_derive_state_available_exhausted_unknown_stale():
    now = parse_time("2026-12-05T00:30:00Z")
    assert derive_state([obs("seat_state", {"state": "available"})], now)["state"] == "available"
    assert derive_state([obs("seat_state", {"state": "exhausted"})], now)["state"] == "exhausted"
    assert derive_state([], now)["state"] == "unknown"

    stale = derive_state([obs("seat_state", {"state": "available"}, stale_after="2026-12-05T00:10:00Z")], now)
    assert stale["state"] == "unknown"


def test_derive_state_multi_window_most_restrictive():
    # Same-collect windows that disagree (5h has headroom, weekly is spent)
    # must resolve to the most restrictive state — a seat is only as usable
    # as its tightest quota window.
    now = parse_time("2026-12-05T00:30:00Z")
    five_h = obs(
        "quota_usage",
        {"used": 0, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
    )
    five_h["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    weekly = obs(
        "quota_usage",
        {"used": 100, "limit": 100, "reset_at": "2026-12-07T00:00:00Z"},
    )
    weekly["signal"]["window"] = {"kind": "weekly", "duration": "P7D"}
    assert derive_state([five_h, weekly], now)["state"] == "exhausted"

    # Contradictory readings of the SAME window at the same instant stay
    # unresolved — the data itself can't be trusted.
    other = obs(
        "quota_usage",
        {"used": 100, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
    )
    other["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    result = derive_state([five_h, other], now)
    assert result["state"] == "unknown"
    assert result["conflict"] is True


def test_derive_state_distinct_quota_pools_partial_capacity():
    # agy reports independent pools per model family ("Gemini Models" vs
    # "Claude and GPT models"): one pool spent must not mark the seat fully
    # exhausted while another pool still serves.
    now = parse_time("2026-12-05T00:30:00Z")

    def quota(group, bucket, used, reset):
        return obs(
            "quota_usage",
            {"used": used, "limit": 100, "reset_at": reset, "group": group, "limit_kind": bucket},
        )

    gemini_w = quota("Gemini Models", "gemini-weekly", 7, "2026-12-10T00:00:00Z")
    gemini_5h = quota("Gemini Models", "gemini-5h", 11, "2026-12-05T05:00:00Z")
    claude_w = quota("Claude and GPT models", "3p-weekly", 100, "2026-12-07T00:00:00Z")
    result = derive_state([gemini_w, gemini_5h, claude_w], now)
    assert result["state"] == "constrained"
    assert result["reset_at"] == "2026-12-07T00:00:00Z"

    # every pool spent -> the seat really is exhausted
    gemini_dead = quota("Gemini Models", "gemini-weekly", 100, "2026-12-10T00:00:00Z")
    assert derive_state([gemini_dead, claude_w], now)["state"] == "exhausted"


def test_derive_state_unknown_never_masks_fresh_known():
    # A probe that couldn't measure emits an unknown-state observation —
    # absence of evidence. It must not override a still-fresh affirmative
    # reading (opencode flap: transient API failure stamped unknown over
    # fresh 0% quota windows).
    now = parse_time("2026-12-05T00:30:00Z")
    quota = obs(
        "quota_usage",
        {"used": 0, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
        observed_at="2026-12-05T00:00:00Z",
        stale_after="2026-12-05T01:00:00Z",
    )
    flap = obs(
        "seat_state",
        {"state": "unknown"},
        observed_at="2026-12-05T00:10:00Z",
        stale_after="2026-12-05T01:10:00Z",
    )
    result = derive_state([quota, flap], now)
    assert result["state"] == "available"

    # Symmetric: a stale-but-fresh exhausted reading also stands.
    dead = obs(
        "quota_usage",
        {"used": 100, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
        observed_at="2026-12-05T00:00:00Z",
        stale_after="2026-12-05T01:00:00Z",
    )
    assert derive_state([dead, flap], now)["state"] == "exhausted"

    # But a known failure observation still overrides everything.
    auth = obs(
        "failure_observation",
        {"class": "auth_expired"},
        observed_at="2026-12-05T00:11:00Z",
        stale_after="2026-12-05T01:11:00Z",
    )
    assert derive_state([quota, flap, auth], now)["state"] == "expired"

    # And unknown-only remains unknown.
    assert derive_state([flap], now)["state"] == "unknown"

    # Same-instant unknown + known is not a conflict — unknown is not
    # a contradictory claim about capacity, it's no claim at all.
    same_instant_unknown = obs(
        "seat_state",
        {"state": "unknown"},
        observed_at="2026-12-05T00:00:00Z",
        stale_after="2026-12-05T01:00:00Z",
    )
    result = derive_state([quota, same_instant_unknown], now)
    assert result["state"] == "available"
    assert result["conflict"] is False


def test_derive_state_multi_window_reset_at_deterministic():
    # gh-109: two fresh windows reported in one cycle tie on freshness,
    # precedence, and state. The seat-level reset_at must be the earliest
    # upcoming reset, independent of observation order — never whichever
    # window happened to iterate first.
    now = parse_time("2026-12-05T00:30:00Z")
    session = obs(
        "quota_usage",
        {"used": 40, "limit": 100, "reset_at": "2026-12-05T02:00:00Z", "limit_kind": "session"},
    )
    session["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    weekly = obs(
        "quota_usage",
        {"used": 50, "limit": 100, "reset_at": "2026-12-07T00:00:00Z", "limit_kind": "weekly_all"},
    )
    weekly["signal"]["window"] = {"kind": "weekly", "duration": "P7D"}

    forward = derive_state([session, weekly], now)
    reverse = derive_state([weekly, session], now)
    assert forward["reset_at"] == "2026-12-05T02:00:00Z"
    assert reverse["reset_at"] == "2026-12-05T02:00:00Z"
    assert forward["state"] == reverse["state"] == "available"


def test_quota_windows_document_surfaces_all_windows():
    now = parse_time("2026-12-05T00:30:00Z")
    session = obs(
        "quota_usage",
        {"used": 40, "limit": 100, "reset_at": "2026-12-05T02:00:00Z", "limit_kind": "session"},
    )
    session["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    weekly = obs(
        "quota_usage",
        {"used": 50, "limit": 100, "reset_at": "2026-12-07T00:00:00Z", "limit_kind": "weekly_all"},
    )
    weekly["signal"]["window"] = {"kind": "weekly", "duration": "P7D"}
    stale = obs(
        "quota_usage",
        {"used": 10, "limit": 100, "reset_at": "2026-12-10T00:00:00Z", "limit_kind": "monthly"},
        stale_after="2026-12-05T00:10:00Z",
    )
    stale["signal"]["window"] = {"kind": "monthly", "duration": "P30D"}

    windows = quota_windows_document([weekly, session, stale], now)
    assert [w["facts"]["limit_kind"] for w in windows] == ["session", "weekly_all", "monthly"]
    resets = {w["facts"]["limit_kind"]: w["reset_at"] for w in windows}
    assert resets == {
        "session": "2026-12-05T02:00:00Z",
        "weekly_all": "2026-12-07T00:00:00Z",
        "monthly": "2026-12-10T00:00:00Z",
    }
    fresh = {w["facts"]["limit_kind"]: w["fresh"] for w in windows}
    assert fresh == {"session": True, "weekly_all": True, "monthly": False}
    assert all(w["state"] == "available" for w in windows)

    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [weekly, session, stale], now)
    assert [w["facts"]["limit_kind"] for w in snap["windows"]] == ["session", "weekly_all", "monthly"]
    assert snap["reset_at"]["value"] == "2026-12-05T02:00:00Z"


def test_derive_state_reset_at_prefers_upcoming_over_past_and_none():
    now = parse_time("2026-12-05T00:30:00Z")
    upcoming = obs(
        "quota_usage",
        {"used": 10, "limit": 100, "reset_at": "2026-12-05T06:00:00Z", "limit_kind": "daily"},
    )
    passed = obs(
        "quota_usage",
        {"used": 10, "limit": 100, "reset_at": "2026-12-05T00:10:00Z", "limit_kind": "hourly"},
    )
    none = obs("quota_usage", {"used": 10, "limit": 100, "limit_kind": "none-reset"})
    assert derive_state([none, passed, upcoming], now)["reset_at"] == "2026-12-05T06:00:00Z"
    assert derive_state([none, passed], now)["reset_at"] == "2026-12-05T00:10:00Z"
    assert derive_state([none], now)["reset_at"] is None


def test_snapshot_and_freshness_document():
    now = parse_time("2026-12-05T00:30:00Z")
    observations = [
        obs("seat_state", {"state": "available"}),
        {
            **obs("quota_usage", {"used": 75, "limit": 100, "reset_at": "2026-12-05T01:00:00Z"}),
            "observation_id": "o-quota",
            "idempotency_key": "k-quota",
        },
    ]
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, observations, now)
    assert snap["schema_version"] == "metewright.snapshot.v1"
    assert snap["state"]["value"] in {"available", "exhausted", "unknown", "constrained"}
    fresh = freshness_document(snap, now)
    assert "age_seconds" in fresh


def test_snapshot_freshness_ignores_retained_stale_signals():
    now = parse_time("2026-12-05T00:30:00Z")
    observations = [
        # Stale reading retained for visibility — must not pin the seat stale.
        obs(
            "quota_usage",
            {"used": 10, "limit": 100, "limit_kind": "monthly"},
            observed_at="2026-12-04T00:00:00Z",
            stale_after="2026-12-04T01:00:00Z",
        ),
        obs("quota_usage", {"used": 40, "limit": 100, "limit_kind": "session", "reset_at": "2026-12-05T01:00:00Z"}),
        obs("seat_state", {"state": "available"}),
    ]
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, observations, now)
    assert snap["stale_after"] == "2026-12-05T01:00:00.000Z"
    fresh = freshness_document(snap, now)
    assert fresh["fresh"] is True
    assert fresh["stale"] is False


def test_snapshot_freshness_stale_when_only_stale_signals():
    now = parse_time("2026-12-05T00:30:00Z")
    observations = [
        obs(
            "quota_usage",
            {"used": 10, "limit": 100},
            observed_at="2026-12-04T00:00:00Z",
            stale_after="2026-12-04T01:00:00Z",
        )
    ]
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, observations, now)
    fresh = freshness_document(snap, parse_time("2026-12-05T00:30:01Z"))
    assert fresh["fresh"] is False
    assert fresh["stale"] is True


def test_availability_projection():
    now = parse_time("2026-12-05T00:30:00Z")

    # An available seat is available now.
    assert availability_projection([obs("seat_state", {"state": "available"})], now) == {
        "at": "2026-12-05T00:30:00.000Z",
        "basis": "currently_available",
    }

    # Exhausted on the 5h (reset 05:00) AND constrained on the weekly (reset
    # Dec 7): the seat is only available once BOTH degraded windows reset —
    # take the latest.
    five_h = obs("quota_usage", {"used": 100, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"})
    five_h["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    weekly = obs("quota_usage", {"used": 95, "limit": 100, "reset_at": "2026-12-07T00:00:00Z"})
    weekly["signal"]["window"] = {"kind": "weekly", "duration": "P7D"}
    proj = availability_projection([five_h, weekly], now)
    assert proj["at"] == "2026-12-07T00:00:00Z"
    assert proj["basis"] == "window_reset"

    # Expired-by-credits with a future window reset is recoverable on schedule.
    credit = obs("failure_observation", {"class": "billing_or_credits"})
    proj = availability_projection([credit, five_h], now)
    assert proj["at"] == "2026-12-05T05:00:00Z"
    assert proj["basis"] == "credits_reset"

    # Expired with no quota window to recover on needs a human.
    proj = availability_projection([credit], now)
    assert proj["at"] is None
    assert proj["basis"] == "manual_reauth"

    # Degraded but the provider never published a reset: honest "don't know".
    no_reset = obs("quota_usage", {"used": 100, "limit": 100})
    proj = availability_projection([no_reset], now)
    assert proj["at"] is None
    assert proj["basis"] == "insufficient_evidence"

    # A degraded window whose reset already passed does not extend the wait.
    passed = obs("quota_usage", {"used": 100, "limit": 100, "reset_at": "2026-12-05T00:10:00Z"})
    proj = availability_projection([passed, five_h], now)
    assert proj["at"] == "2026-12-05T05:00:00Z"

    # Stale observations are not evidence for availability.
    stale = obs(
        "quota_usage",
        {"used": 100, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
        stale_after="2026-12-05T00:10:00Z",
    )
    proj = availability_projection([stale, obs("seat_state", {"state": "available"})], now)
    assert proj["basis"] == "currently_available"


def test_derivation_fixtures_smoke():
    fixtures = sorted((ROOT / "examples" / "derivation").glob("*.json"))
    assert fixtures
    for path in fixtures:
        data = json.loads(path.read_text())
        now = parse_time(data["now"])
        result = derive_state(data["observations"], now)
        assert result["state"] == data["expect"]["state"]


def _sessions(active, limit, **kwargs):
    observation = obs("concurrency", {"active": active, "limit": limit}, **kwargs)
    observation["signal"].update({"unit": "concurrency", "window": None})
    return observation


def _quota(used=10, limit=100):
    observation = obs("quota_usage", {"used": used, "limit": limit, "reset_at": "2026-12-05T05:00:00Z"})
    observation["signal"].update({"unit": "requests", "window": {"kind": "rolling", "duration": "PT5H"}})
    return observation


def test_concurrency_full_floors_available_seat_at_constrained():
    from metewright.derive import concurrency_document

    now = parse_time("2026-12-05T00:30:00Z")
    full = snapshot_document(("p", "a", "s"), [_quota(), _sessions(3, 3)], now)
    assert (full["state"]["value"], full["quota_state"], full["constraint"]) == (
        "constrained",
        "available",
        "concurrency",
    )
    assert full["availability"] == {"at": None, "basis": "session_ceiling"}
    roomy = snapshot_document(("p", "a", "s"), [_quota(), _sessions(1, 3)], now)
    assert (roomy["state"]["value"], roomy["constraint"]) == ("available", None)
    assert roomy["concurrency"]["session_headroom"] == 2
    # Concurrency never participates in quota derivation.
    assert derive_state([_sessions(0, 5)], now)["state"] == "unknown"
    assert concurrency_document([], now)["known"] is False


def test_concurrency_never_masks_quota_exhaustion_or_fabricates_headroom():
    now = parse_time("2026-12-05T00:30:00Z")
    drained = snapshot_document(("p", "a", "s"), [_quota(used=100), _sessions(0, 5)], now)
    assert (drained["state"]["value"], drained["constraint"]) == ("exhausted", None)
    stale = snapshot_document(("p", "a", "s"), [_quota(), _sessions(0, 5, stale_after="2026-12-05T00:10:00Z")], now)
    assert stale["concurrency"]["known"] is False and stale["concurrency"]["session_headroom"] is None


def test_lease_derived_concurrency_matches_provider_signal():
    from metewright.derive import format_time, lease_concurrency_observation

    now = parse_time("2026-12-05T00:30:00Z")
    derived = lease_concurrency_observation(("p", "a", "s"), 2, 2, now)
    assert derived["observed_at"] == format_time(now)
    via_lease = snapshot_document(("p", "a", "s"), [_quota()], now, derived)
    via_probe = snapshot_document(("p", "a", "s"), [_quota(), _sessions(2, 2)], now)
    for field in ("known", "active", "limit", "session_headroom", "full"):
        assert via_lease["concurrency"][field] == via_probe["concurrency"][field]
    assert via_lease["state"]["value"] == via_probe["state"]["value"] == "constrained"
    assert lease_concurrency_observation(("p", "a", "s"), None, 0, now) is None




# --- gh-153: rate-limit capacity class ---------------------------------------


def rate_obs(
    remaining,
    observed_at="2026-12-05T00:00:00Z",
    stale_after="2026-12-05T01:00:00Z",
    reset_at="2026-12-05T00:45:00Z",
    unit="requests",
):
    facts = {"limit": 60, "remaining": remaining, "reset_at": reset_at}
    observation = obs("rate_limit", facts, observed_at, stale_after)
    observation["observation_id"] += f"-{unit}-{remaining}"
    observation["signal"]["unit"] = unit
    observation["signal"]["window"] = {"kind": "rolling", "duration": "PT1M"}
    return observation


def quota_ok():
    return obs("quota_usage", {"used": 10, "limit": 100, "reset_at": "2026-12-08T00:00:00Z"})


def test_rate_limit_at_ceiling_floors_constrained_without_quota_exhaustion():
    from metewright.derive import rate_limit_summary

    now = parse_time("2026-12-05T00:30:00Z")
    observations = [quota_ok(), rate_obs(0)]
    derived = derive_state(observations, now)
    assert derived["state"] == "constrained"
    assert derived["rate_limited"] is True
    assert derived["reset_at"] == "2026-12-05T00:45:00Z"
    assert [w["state"] for w in quota_windows_document(observations, now)] == ["available"]
    assert rate_limit_summary(observations, now)["status"] == "at_ceiling"
    assert availability_projection(observations, now) == {"at": "2026-12-05T00:45:00Z", "basis": "window_reset"}


def test_rate_limit_headroom_keeps_available_and_does_not_mask_exhaustion():
    now = parse_time("2026-12-05T00:30:00Z")
    assert derive_state([quota_ok(), rate_obs(30)], now)["state"] == "available"
    exhausted = obs("quota_usage", {"used": 100, "limit": 100, "reset_at": "2026-12-08T00:00:00Z"})
    # A rate ceiling never upgrades or replaces a quota-exhausted state.
    assert derive_state([exhausted, rate_obs(0)], now)["state"] == "exhausted"
    assert derive_state([exhausted, rate_obs(30)], now)["state"] == "exhausted"


def test_rate_limit_stale_or_reset_passed_is_not_headroom():
    from metewright.derive import rate_limit_summary, rate_limit_windows_document

    now = parse_time("2026-12-05T00:30:00Z")
    stale = rate_obs(0, stale_after="2026-12-05T00:10:00Z")
    assert derive_state([quota_ok(), stale], now)["state"] == "available"
    summary = rate_limit_summary([stale], now)
    assert summary["status"] == "stale" and summary["remaining_ratio"] is None
    passed = rate_obs(0, reset_at="2026-12-05T00:20:00Z")
    assert derive_state([quota_ok(), passed], now)["state"] == "available"
    window = rate_limit_windows_document([passed], now)[0]
    assert window["status"] == "reset_passed" and window["remaining_ratio"] is None
    assert rate_limit_summary([], now)["status"] == "unknown"


def test_rate_limit_snapshot_validates_against_schema():
    from jsonschema import Draft202012Validator, FormatChecker

    now = parse_time("2026-12-05T00:30:00Z")
    observations = [quota_ok(), rate_obs(0), rate_obs(5, unit="tokens")]
    for item in observations:
        item["identity"]["observer"] = None
        item["provenance"].pop("confidence", None)
        item["signal"].setdefault("unit", "requests")
        item["signal"].setdefault("window", None)
    snapshot = snapshot_document(("p", "a", "s"), observations, now)
    assert len(snapshot["rate_limits"]) == 2
    schema = json.loads((ROOT / "schemas" / "snapshot.schema.json").read_text())
    errors = list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(snapshot))
    assert not errors, [e.message for e in errors]
def credit_obs(facts, observed_at="2026-12-05T00:00:00Z", stale_after="2026-12-05T01:00:00Z"):
    item = obs("credit_balance", facts, observed_at=observed_at, stale_after=stale_after)
    item["signal"]["unit"] = "credits"
    item["signal"]["window"] = {"kind": "unknown", "duration": None}
    return item


def test_credit_expired_gates_quota_headroom_and_stays_distinct_from_reset():
    now = parse_time("2026-12-05T00:30:00Z")
    quota = obs(
        "quota_usage",
        {"used": 10, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
    )
    quota["signal"]["unit"] = "requests"
    quota["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    credit = credit_obs({"remaining": 20, "expires_at": "2026-12-05T00:10:00Z", "pool": "signup"})

    derived = derive_state([quota, credit], now)
    assert derived["state"] == "expired"
    assert derived["reset_at"] is None

    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [quota, credit], now)
    assert snap["state"]["value"] == "expired"
    assert snap["reset_at"]["value"] is None
    assert snap["windows"][0]["reset_at"] == "2026-12-05T05:00:00Z"
    assert snap["credits"][0]["expires_at"] == "2026-12-05T00:10:00Z"
    assert snap["credits"][0]["state"] == "expired"
    assert snap["availability"] == {"at": None, "basis": "credits_expired"}


def test_credit_missing_expiry_is_unknown_not_assumed_rollover():
    now = parse_time("2026-12-05T00:30:00Z")
    credit = credit_obs({"remaining": 20, "pool": "signup"})

    derived = derive_state([credit], now)
    assert derived["state"] == "unknown"
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [credit], now)
    assert snap["credits"][0]["state"] == "unknown"
    assert snap["credits"][0]["expiry"] == "unknown"
    assert snap["credits"][0]["expires_at"] is None
    assert snap["availability"] == {"at": None, "basis": "insufficient_evidence"}


def test_credit_pools_are_not_collapsed():
    now = parse_time("2026-12-05T00:30:00Z")
    signup = credit_obs({"remaining": 0, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    promo = credit_obs(
        {"remaining": 20, "expires_at": "2026-12-07T00:00:00Z", "pool": "promo"},
        observed_at="2026-12-05T00:01:00Z",
        stale_after="2026-12-05T01:01:00Z",
    )
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [signup, promo], now)
    assert {entry["pool"] for entry in snap["credits"]} == {"signup", "promo"}


def test_credit_topup_supersedes_drained_reading_in_same_pool():
    now = parse_time("2026-12-05T00:30:00Z")
    drained = credit_obs(
        {"remaining": 0, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"},
        observed_at="2026-12-05T00:00:00Z",
    )
    topped_up = credit_obs(
        {"remaining": 50, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"},
        observed_at="2026-12-05T00:10:00Z",
        stale_after="2026-12-05T01:10:00Z",
    )
    derived = derive_state([drained, topped_up], now)
    assert derived["state"] == "available"


def test_credit_state_matrix():
    now = parse_time("2026-12-05T00:30:00Z")
    future = "2026-12-06T00:00:00Z"
    assert credit_state({"remaining": 10, "expires_at": future}, now) == "available"
    assert credit_state({"remaining": 0, "expires_at": future}, now) == "exhausted"
    assert credit_state({"remaining": 0, "expires_at": "2026-12-05T00:00:00Z"}, now) == "expired"
    assert credit_state({"remaining": 10, "expires_at": "not-a-time"}, now) == "unknown"
    assert credit_state({"remaining": None, "expires_at": future}, now) == "unknown"
    assert credit_state({"remaining": True, "expires_at": future}, now) == "unknown"


def test_credit_depleted_has_no_automatic_recovery_time():
    now = parse_time("2026-12-05T00:30:00Z")
    credit = credit_obs({"remaining": 0, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    derived = derive_state([credit], now)
    assert derived["state"] == "exhausted"
    assert derived["reset_at"] is None
    assert availability_projection([credit], now) == {"at": None, "basis": "credits_depleted"}


def test_stale_expired_credit_does_not_gate_newer_quota_evidence():
    now = parse_time("2026-12-05T00:30:00Z")
    quota = obs(
        "quota_usage",
        {"used": 10, "limit": 100, "reset_at": "2026-12-05T05:00:00Z"},
    )
    quota["signal"]["unit"] = "requests"
    quota["signal"]["window"] = {"kind": "rolling", "duration": "PT5H"}
    stale_credit = credit_obs(
        {"remaining": 20, "expires_at": "2026-12-05T00:10:00Z", "pool": "signup"},
        stale_after="2026-12-05T00:20:00Z",
    )
    assert derive_state([quota, stale_credit], now)["state"] == "available"
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [stale_credit], now)
    assert snap["credits"][0]["fresh"] is False


def test_credit_window_representation_does_not_split_pool():
    null_window = credit_obs({"remaining": 5, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    null_window["signal"]["window"] = None
    unknown_window = credit_obs({"remaining": 5, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    assert capacity_signal_key(null_window["signal"]) == capacity_signal_key(unknown_window["signal"])
    assert len(latest_capacity_signals([null_window, unknown_window])) == 1


def test_credit_document_invalid_expiry_and_pool_fallback_stay_unknown():
    now = parse_time("2026-12-05T00:30:00Z")
    credit = credit_obs({"remaining": 5, "expires_at": "not-a-time"})
    snap = snapshot_document({"provider": "p", "account": "a", "seat": "s"}, [credit], now)
    entry = snap["credits"][0]
    assert entry["pool"] == "credits"
    assert entry["seconds_to_expiry"] is None
    assert entry["state"] == "unknown"


def test_equal_authority_credit_conflict_is_unknown_not_input_order():
    now = parse_time("2026-12-05T00:30:00Z")
    expired = credit_obs({"remaining": 20, "expires_at": "2026-12-05T00:10:00Z", "pool": "signup"})
    available = credit_obs({"remaining": 20, "expires_at": "2026-12-06T00:10:00Z", "pool": "signup"})
    result = derive_state([expired, available], now)
    assert result["state"] == "unknown"
    assert result["conflict"] is True
    assert derive_state([available, expired], now)["state"] == "unknown"


def test_credit_any_lapsed_pool_gates_even_with_sibling_pool_balance():
    # Documented v1 semantics (observation-contract.md): each emitted pool is
    # an independently required credit dimension — Metewright cannot know
    # whether two labeled grants are fungible, and it never fabricates
    # availability. Producers with interchangeable grants aggregate them
    # before emission.
    now = parse_time("2026-12-05T00:30:00Z")
    drained_signup = credit_obs({"remaining": 0, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    usable_promo = credit_obs({"remaining": 500, "expires_at": "2027-01-06T00:00:00Z", "pool": "promo"})
    derived = derive_state([drained_signup, usable_promo], now)
    assert derived["state"] == "exhausted"


def test_credit_expired_pool_outranks_exhausted_pool():
    now = parse_time("2026-12-05T00:30:00Z")
    drained = credit_obs({"remaining": 0, "expires_at": "2026-12-06T00:00:00Z", "pool": "signup"})
    lapsed = credit_obs(
        {"remaining": 40, "expires_at": "2026-12-05T00:10:00Z", "pool": "promo"},
        observed_at="2026-12-05T00:01:00Z",
        stale_after="2026-12-05T01:01:00Z",
    )
    derived = derive_state([drained, lapsed], now)
    assert derived["state"] == "expired"
    assert derived["reset_at"] is None
    assert availability_projection([drained, lapsed], now) == {"at": None, "basis": "credits_expired"}
