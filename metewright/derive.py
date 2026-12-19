from datetime import datetime, timedelta, timezone

from metewright.predict import analyze_burn_rate

FAILURE_STATES = {
    "quota_exhausted": "exhausted",
    "rate_limited": "constrained",
    "billing_or_credits": "expired",
    "auth_expired": "expired",
    "misconfigured": "unknown",
    "provider_error": "unknown",
    "aborted_or_timeout": "unknown",
    "unknown": "unknown",
}
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)
PROVENANCE_PRECEDENCE = {
    "official-api": 5,
    "probe": 4,
    "manual": 3,
    "observed-failure": 2,
    "inferred": 1,
}
CAPACITY_SIGNAL_TYPES = {"quota_usage", "failure_observation", "seat_state"}
# RPM/TPM ceilings (gh-153) are a capacity class distinct from quota windows:
# a seat can hold subscription quota and still be unusable right now because
# it sits at its rate ceiling. `rate_limit` signals do NOT compete with quota
# evidence in `derive_state` — they only *floor* the derived state at
# `constrained` while a fresh reading reports `remaining <= 0`, so a rate
# ceiling is never mistaken for quota exhaustion (and vice versa).
RATE_LIMIT_SIGNAL_TYPE = "rate_limit"
# A seat is only as usable as its most restrictive quota window: when
# same-freshness evidence disagrees (e.g. a probe reporting a 5h window at
# 0% and a weekly window at 100%), the seat derives to the most restrictive
# state rather than falling back to unknown. The exception is independent
# quota pools (quota_usage signals carrying distinct `facts.group` names,
# e.g. agy "Gemini Models" vs "Claude and GPT models"): pools gate different
# model families, so the seat derives from its least restrictive pool,
# floored at `constrained` while any pool is degraded.
STATE_RESTRICTION = {
    "expired": 0,
    "exhausted": 1,
    "disabled": 2,
    "constrained": 3,
    "unknown": 4,
    "available": 5,
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value, label="timestamp") -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not ISO-8601: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone: {value}")
    return parsed.astimezone(timezone.utc)


def observation_state(observation):
    signal = observation["signal"]
    facts = signal.get("facts", {})
    reset_at = facts.get("reset_at")
    if signal["type"] == "quota_usage":
        used = facts.get("used")
        limit = facts.get("limit")
        if used is None or limit is None or limit <= 0:
            return "unknown", reset_at
        if used >= limit:
            return "exhausted", reset_at
        if (limit - used) / limit <= 0.2:
            return "constrained", reset_at
        return "available", reset_at
    if signal["type"] == "failure_observation":
        return FAILURE_STATES[facts["class"]], reset_at
    if signal["type"] == "seat_state":
        return facts["state"], reset_at
    if signal["type"] == RATE_LIMIT_SIGNAL_TYPE:
        remaining = rate_limit_remaining(facts)
        if remaining is None:
            return "unknown", reset_at
        # A rate ceiling recovers on its own rolling window; it is never
        # `exhausted` (that word is reserved for subscription quota).
        return ("constrained" if remaining <= 0 else "available"), reset_at
    return "unknown", reset_at


def rate_limit_remaining(facts):
    """Remaining rate budget from `facts.remaining`, else `limit - used`; None if unknown."""
    remaining = facts.get("remaining")
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
        return remaining
    used = facts.get("used")
    limit = facts.get("limit")
    if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and not isinstance(used, bool):
        return limit - used
    return None


def _is_fresh(observation, now: datetime) -> bool:
    observed_at = parse_time(observation["observed_at"], "observed_at")
    stale_after = parse_time(observation["stale_after"], "stale_after")
    return observed_at - now <= CLOCK_SKEW_TOLERANCE and now <= stale_after


def rate_limit_ceilings(observations, now: datetime):
    """Fresh, latest-per-window rate_limit readings at their ceiling (remaining <= 0).

    A reading whose own `reset_at` has passed no longer constrains: the
    rolling window has replenished (but that is not evidence of headroom
    either — `rate_limit_windows_document` labels it accordingly).
    """
    ceilings = []
    for observation in latest_rate_limit_signals(observations):
        if not _is_fresh(observation, now):
            continue
        state, reset_at = observation_state(observation)
        if state != "constrained":
            continue
        if reset_at is not None and parse_time(reset_at, "facts.reset_at") <= now:
            continue
        ceilings.append(observation)
    return ceilings


def derive_state(observations, now: datetime):
    derived = _derive_capacity_state(observations, now)
    return _apply_rate_limit_floor(derived, observations, now)


def _apply_rate_limit_floor(derived, observations, now: datetime):
    """Floor the seat at `constrained` while a fresh rate signal is at its ceiling.

    Only `available`/`unknown` are raised to `constrained`; more restrictive
    quota-derived states (`exhausted`, `expired`, `disabled`) stand. Quota
    window states are untouched — `quota_windows_document` still reports
    each window's own state.
    """
    ceilings = rate_limit_ceilings(observations, now)
    derived["rate_limited"] = bool(ceilings)
    if not ceilings or derived["state"] not in {"available", "unknown"}:
        return derived

    # Seat returns from the rate floor when the LAST at-ceiling window resets.
    def reset_key(observation):
        reset_at = observation["signal"].get("facts", {}).get("reset_at")
        return (reset_at is not None, parse_time(reset_at, "facts.reset_at") if reset_at else now)

    selected = max(ceilings, key=reset_key)
    return {
        **derived,
        "state": "constrained",
        "reset_at": selected["signal"].get("facts", {}).get("reset_at"),
        "basis": selected["provenance"]["kind"],
        "selected": selected,
        "conflict": False,
        "rate_limited": True,
    }


def _derive_capacity_state(observations, now: datetime):
    candidates = []
    for observation in observations:
        if observation["signal"]["type"] not in CAPACITY_SIGNAL_TYPES:
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > stale_after:
            continue
        state, reset_at = observation_state(observation)
        if state in {"constrained", "exhausted"} and reset_at is not None:
            if parse_time(reset_at, "facts.reset_at") <= now:
                continue
        candidates.append(
            {
                "observed_at": min(observed_at, now),
                "state": state,
                "reset_at": reset_at,
                "precedence": PROVENANCE_PRECEDENCE[observation["provenance"]["kind"]],
                "basis": observation["provenance"]["kind"],
                "observation": observation,
            }
        )
    if not candidates:
        return {"state": "unknown", "reset_at": None, "basis": None, "selected": None, "conflict": False}
    # An observation that resolves to `unknown` is absence of evidence — a
    # probe that couldn't measure (transient API failure, a status surface
    # with no quota view) must not mask fresh affirmative readings. Unknown
    # candidates only compete when nothing fresh is known.
    known = [item for item in candidates if item["state"] != "unknown"]
    if known:
        candidates = known
    latest = max(item["observed_at"] for item in candidates)
    latest_candidates = [item for item in candidates if item["observed_at"] == latest]
    strongest = max(item["precedence"] for item in latest_candidates)
    strongest_candidates = [item for item in latest_candidates if item["precedence"] == strongest]
    states = {item["state"] for item in strongest_candidates}
    if len(states) != 1:
        state_by_key = {}
        for item in strongest_candidates:
            key = capacity_signal_key(item["observation"]["signal"])
            if state_by_key.setdefault(key, item["state"]) != item["state"]:
                return {
                    "state": "unknown",
                    "reset_at": None,
                    "basis": None,
                    "selected": None,
                    "conflict": True,
                }
        strongest_candidates = _collapse_disagreement(strongest_candidates)
    selected = min(strongest_candidates, key=lambda item: _selection_key(item, now))
    return {
        "state": selected["state"],
        "reset_at": selected["reset_at"],
        "basis": selected["basis"],
        "selected": selected["observation"],
        "conflict": False,
    }


def availability_projection(observations, now: datetime):
    """When does this seat return to `available`, per the evidence we hold?

    - available now → {"at": <now>, "basis": "currently_available"}
    - constrained/exhausted → the LATEST reset_at among fresh windows that
      derive to a degraded state: a seat is only as usable as its tightest
      window, so every degraded window must reset before it is available.
    - expired with a recoverable window (billing/credits failures still carry
      quota windows) → that reset; without one → manual re-auth.
    - unknown/no usable evidence → {"at": None, "basis": "insufficient_evidence"}
    """
    derived = derive_state(observations, now)
    state = derived["state"]
    if state == "available":
        return {"at": format_time(now), "basis": "currently_available"}
    degraded_resets = []
    for observation in observations:
        if observation["signal"]["type"] not in CAPACITY_SIGNAL_TYPES:
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > stale_after:
            continue
        signal_state, reset_at = observation_state(observation)
        if signal_state in {"constrained", "exhausted"} and reset_at is not None:
            if parse_time(reset_at, "facts.reset_at") > now:
                degraded_resets.append(reset_at)
    if state == "constrained":
        for observation in rate_limit_ceilings(observations, now):
            reset_at = observation["signal"].get("facts", {}).get("reset_at")
            if reset_at is not None:
                degraded_resets.append(reset_at)
    if degraded_resets:
        basis = "window_reset" if state != "expired" else "credits_reset"
        return {"at": max(degraded_resets, key=lambda value: parse_time(value, "facts.reset_at")), "basis": basis}
    if state == "expired":
        return {"at": None, "basis": "manual_reauth"}
    return {"at": None, "basis": "insufficient_evidence"}


def identity_key(identity):
    return identity["provider"], identity.get("account"), identity["seat"]


def group_observations(observations):
    grouped = {}
    for observation in observations:
        key = identity_key(observation["identity"])
        grouped.setdefault(key, []).append(observation)
    for group in grouped.values():
        group.sort(key=lambda observation: parse_time(observation["observed_at"], "observed_at"))
    return grouped


def capacity_signal_key(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    window_identity = (facts.get("limit_kind"), facts.get("model")) if signal["type"] == "quota_usage" else (None, None)
    return (signal["type"], signal.get("unit"), window.get("kind"), window.get("duration"), *window_identity)


def _restriction(item):
    return (STATE_RESTRICTION.get(item["state"], STATE_RESTRICTION["unknown"]), item["basis"])


def _collapse_disagreement(candidates):
    """Pick one representative candidate when equally-strong evidence disagrees.

    quota_usage signals under distinct `facts.group` names are independent
    pools (e.g. agy "Gemini Models" vs "Claude and GPT models") — each gates a
    different model family, so a seat is usable while ANY pool retains
    capacity: take the least restrictive pool, floored at `constrained` while
    any pool is degraded. Buckets inside one group are redundant timeframes of
    the same pool and stay most-restrictive, as do non-pool signals (seat
    states, failures) merged against the pool result.
    """
    pools = {}
    rest = []
    for item in candidates:
        signal = item["observation"]["signal"]
        group = signal.get("facts", {}).get("group") if signal["type"] == "quota_usage" else None
        if group:
            pools.setdefault(group, []).append(item)
        else:
            rest.append(item)
    if len(pools) < 2:
        return [min(candidates, key=_restriction)]
    winners = [min(members, key=_restriction) for members in pools.values()]
    usable = [winner["state"] for winner in winners if winner["state"] != "unknown"]
    if usable:
        best = max(usable, key=lambda state: STATE_RESTRICTION[state])
        degraded = [w for w in winners if STATE_RESTRICTION.get(w["state"], 4) < STATE_RESTRICTION["available"]]
        if best == "available" and degraded:
            merged = "constrained"
            rep = min(degraded, key=_restriction)
        else:
            merged = best
            rep = min((w for w in winners if w["state"] == best), key=_selection_key_wrap)
    else:
        merged, rep = "unknown", winners[0]
    pseudo = {**rep, "state": merged}
    return [min(rest + [pseudo], key=_restriction)]


def _selection_key_wrap(item):
    return _selection_key(item, utc_now())


def _selection_key(item, now: datetime):
    """Deterministic seat-level `reset_at` pick among equally-strong candidates.

    Candidates that tie on freshness, provenance precedence, and derived state
    differ only by which quota window they measure (e.g. a 5h session bucket
    and a weekly bucket reported in the same cycle). The seat-level `reset_at`
    is the EARLIEST UPCOMING reset in that tier — the next point in time at
    which any measured window replenishes. Candidates reporting no reset sort
    last; ties fall back to signal identity and observation id so the result
    never depends on iteration order. Every window's own reset is exposed
    separately via `quota_windows_document` / the snapshot `windows` list.
    """
    reset_at = item["reset_at"]
    if reset_at is None:
        rank, stamp = 2, 0.0
    else:
        parsed = parse_time(reset_at, "facts.reset_at")
        rank, stamp = (0, parsed.timestamp()) if parsed > now else (1, -parsed.timestamp())
    signal = item["observation"]["signal"]
    return (
        rank,
        stamp,
        str(capacity_signal_key(signal)),
        item["observation"].get("observation_id") or "",
    )


def window_label(signal) -> str:
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    base = str(facts.get("limit_kind") or facts.get("model") or window.get("duration") or window.get("kind") or "quota")
    group = facts.get("group")
    if group:
        return f"{group} · {facts.get('bucket') or base}"
    return base


def quota_windows_document(observations, now: datetime):
    """Latest reading per quota window — every window surfaced, none dropped.

    One entry per distinct capacity-signal key (type/unit/window/limit_kind/
    model); each carries the window's own `reset_at`, its derived state, and
    a `fresh` flag so consumers can weight evidence. Stale readings are
    retained for visibility but flagged `fresh: false`. Ordered by upcoming
    reset (soonest first, unknown last), then signal identity — a fully
    deterministic order.
    """
    entries = []
    for observation in latest_capacity_signals(observations):
        signal = observation["signal"]
        if signal["type"] != "quota_usage":
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        stale_after = parse_time(observation["stale_after"], "stale_after")
        facts = signal.get("facts", {})
        used = facts.get("used")
        limit = facts.get("limit")
        remaining = limit - used if isinstance(used, (int, float)) and isinstance(limit, (int, float)) else None
        state, _ = observation_state(observation)
        entries.append(
            (
                capacity_signal_key(signal),
                {
                    "window_label": window_label(signal),
                    "unit": signal.get("unit"),
                    "window": signal.get("window"),
                    "used": used,
                    "limit": limit,
                    "remaining": remaining,
                    "state": state,
                    "reset_at": facts.get("reset_at"),
                    "observed_at": observation["observed_at"],
                    "stale_after": observation["stale_after"],
                    "fresh": observed_at - now <= CLOCK_SKEW_TOLERANCE and now <= stale_after,
                    "provenance": observation["provenance"],
                    "facts": facts,
                },
            )
        )

    def sort_key(pair):
        key, entry = pair
        reset_at = entry["reset_at"]
        if reset_at is None:
            rank, stamp = 2, 0.0
        else:
            parsed = parse_time(reset_at, "facts.reset_at")
            rank, stamp = (0, parsed.timestamp()) if parsed > now else (1, -parsed.timestamp())
        return (rank, stamp, str(key), entry["observed_at"])

    return [entry for _, entry in sorted(entries, key=sort_key)]


def latest_capacity_signals(observations):
    latest = {}
    for observation in observations:
        signal = observation["signal"]
        if signal["type"] not in CAPACITY_SIGNAL_TYPES:
            continue
        key = capacity_signal_key(signal)
        if key not in latest or parse_time(observation["observed_at"], "observed_at") >= parse_time(
            latest[key]["observed_at"], "observed_at"
        ):
            latest[key] = observation
    return sorted(
        latest.values(),
        key=lambda observation: (parse_time(observation["observed_at"], "observed_at"), observation["observation_id"]),
    )


def rate_limit_signal_key(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    return (signal["type"], signal.get("unit"), window.get("kind"), window.get("duration"), facts.get("model"))


def latest_rate_limit_signals(observations):
    latest = {}
    for observation in observations:
        signal = observation["signal"]
        if signal["type"] != RATE_LIMIT_SIGNAL_TYPE:
            continue
        key = rate_limit_signal_key(signal)
        if key not in latest or parse_time(observation["observed_at"], "observed_at") >= parse_time(
            latest[key]["observed_at"], "observed_at"
        ):
            latest[key] = observation
    return sorted(
        latest.values(),
        key=lambda observation: (
            str(rate_limit_signal_key(observation["signal"])),
            observation["observed_at"],
            observation.get("observation_id") or "",
        ),
    )


def rate_limit_label(signal) -> str:
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    unit = signal.get("unit") or "unknown"
    base = f"rate · {unit}"
    if window.get("duration"):
        base += f"/{window['duration']}"
    if facts.get("model"):
        base += f" · {facts['model']}"
    return base


def rate_limit_windows_document(observations, now: datetime):
    """Latest reading per rate-limit window (gh-153), labeled with its evidence status.

    `status` is one of:
    - `at_ceiling` — fresh, `remaining <= 0`, reset still ahead (floors the seat);
    - `headroom` — fresh, `remaining > 0`;
    - `reset_passed` — fresh reading at ceiling whose `reset_at` has passed:
      the window has replenished, but no reading proves current headroom;
    - `stale` — the reading is past `stale_after`; never counted as headroom;
    - `unknown` — fresh but no usable remaining/limit numbers.
    Stale or unmeasurable windows report `remaining_ratio: null` — absent
    evidence is never converted into fabricated headroom.
    """
    entries = []
    for observation in latest_rate_limit_signals(observations):
        signal = observation["signal"]
        facts = signal.get("facts", {})
        fresh = _is_fresh(observation, now)
        state, reset_at = observation_state(observation)
        remaining = rate_limit_remaining(facts)
        limit = facts.get("limit")
        if not fresh:
            status, state = "stale", "unknown"
        elif state == "unknown":
            status = "unknown"
        elif state == "constrained":
            if reset_at is not None and parse_time(reset_at, "facts.reset_at") <= now:
                status, state = "reset_passed", "unknown"
            else:
                status = "at_ceiling"
        else:
            status = "headroom"
        ratio = None
        if status in {"headroom", "at_ceiling"} and isinstance(limit, (int, float)) and limit > 0:
            ratio = round(max(0.0, min(1.0, remaining / limit)), 6)
        entries.append(
            {
                "window_label": rate_limit_label(signal),
                "unit": signal.get("unit"),
                "window": signal.get("window"),
                "limit": limit,
                "used": facts.get("used"),
                "remaining": remaining,
                "remaining_ratio": ratio,
                "state": state,
                "status": status,
                "reset_at": reset_at,
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
                "fresh": fresh,
                "provenance": observation["provenance"],
            }
        )
    return entries


def rate_limit_summary(observations, now: datetime):
    """Seat-level rate headroom: the tightest fresh window, or an explicit stale/unknown label."""
    windows = rate_limit_windows_document(observations, now)
    measured = [w for w in windows if w["status"] in {"headroom", "at_ceiling"}]
    if any(w["status"] == "at_ceiling" for w in windows):
        status = "at_ceiling"
    elif measured:
        status = "headroom"
    elif any(w["status"] == "stale" for w in windows):
        status = "stale"
    else:
        status = "unknown"
    ratios = [w["remaining_ratio"] for w in measured if w["remaining_ratio"] is not None]
    ceilings = [w["reset_at"] for w in windows if w["status"] == "at_ceiling" and w["reset_at"]]
    return {
        "status": status,
        "remaining_ratio": min(ratios) if ratios else None,
        "reset_at": max(ceilings, key=lambda value: parse_time(value, "facts.reset_at")) if ceilings else None,
        "windows": windows,
    }


def inference_provenance(detail):
    return {"kind": "inferred", "source": "metewright-derivation", "detail": detail}


def snapshot_document(identity, observations, now: datetime):
    derived = derive_state(observations, now)
    signals = []
    for observation in latest_capacity_signals(observations):
        signal = observation["signal"]
        signals.append(
            {
                "type": signal["type"],
                "unit": signal.get("unit") or "unknown",
                "window": signal.get("window"),
                "facts": signal.get("facts", {}),
                "provenance": observation["provenance"],
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
            }
        )
    selected = derived["selected"]
    if selected is not None:
        state_provenance = selected["provenance"]
        state_observed_at = selected["observed_at"]
        state_stale_after = selected["stale_after"]
    else:
        detail = "conflicting strongest evidence" if derived["conflict"] else "no fresh usable capacity evidence"
        state_provenance = inference_provenance(detail)
        state_observed_at = format_time(now)
        state_stale_after = format_time(now)
    capacity_observations = [item for item in observations if item["signal"]["type"] in CAPACITY_SIGNAL_TYPES]
    observed_times = [parse_time(item["observed_at"], "observed_at") for item in capacity_observations]
    # Signals retain stale readings for visibility; the snapshot's validity
    # horizon must come only from evidence that is fresh right now, or a
    # retained stale signal pins the seat stale forever.
    fresh_signal_stale_times = [
        stale_after
        for item in signals
        if (stale_after := parse_time(item["stale_after"], "stale_after")) > now
        and parse_time(item["observed_at"], "observed_at") - now <= CLOCK_SKEW_TOLERANCE
    ]
    provider, account, seat = identity
    return {
        "schema_version": "metewright.snapshot.v1",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "topology": topology_for(observations),
        },
        "state": {
            "value": derived["state"],
            "provenance": state_provenance,
            "observed_at": state_observed_at,
            "stale_after": state_stale_after,
        },
        "reset_at": {
            "value": derived["reset_at"],
            "provenance": selected["provenance"]
            if selected is not None
            else inference_provenance("no usable reset evidence"),
            "observed_at": state_observed_at,
            "stale_after": state_stale_after,
        },
        "windows": quota_windows_document(observations, now),
        "rate_limits": rate_limit_windows_document(observations, now),
        "signals": signals,
        "availability": availability_projection(observations, now),
        "prediction": analyze_burn_rate(observations, now)["prediction"],
        "observed_at": format_time(max(observed_times)) if observed_times else format_time(now),
        "stale_after": format_time(min(fresh_signal_stale_times)) if fresh_signal_stale_times else format_time(now),
    }


def topology_for(observations):
    topology = {}
    for observation in observations:
        observer = observation["identity"].get("observer") or {}
        node = observer.get("node")
        harness = observer.get("harness")
        if not node or not harness:
            continue
        key = (node, harness)
        existing = topology.setdefault(
            key,
            {
                "node": node,
                "harness": harness,
                "roles": ["observer"],
                "provenance": observation["provenance"],
            },
        )
        if "_latest" not in existing or parse_time(observation["observed_at"], "observed_at") >= parse_time(
            existing["_latest"], "observed_at"
        ):
            existing["provenance"] = observation["provenance"]
            existing["_latest"] = observation["observed_at"]
    result = []
    for item in topology.values():
        item = dict(item)
        item.pop("_latest", None)
        result.append(item)
    return sorted(result, key=lambda item: (item["node"], item["harness"]))


def freshness_document(snapshot, now: datetime):
    stale_after = parse_time(snapshot["stale_after"], "snapshot.stale_after")
    observed_at = parse_time(snapshot["observed_at"], "snapshot.observed_at")
    evidence_count = len(snapshot["signals"])
    fresh = evidence_count > 0 and now <= stale_after
    return {
        "fresh": fresh,
        "stale": not fresh,
        "age_seconds": max(0.0, (now - observed_at).total_seconds()) if evidence_count else None,
        "evidence_count": evidence_count,
        "stale_after": snapshot["stale_after"],
    }
