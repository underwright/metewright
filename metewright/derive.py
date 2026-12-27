from datetime import datetime, timedelta, timezone
from functools import lru_cache

# Re-exported for backwards compatibility: these definitions moved to
# metewright.evidence (gh-172) so the scan layer can use them without a
# circular import; existing importers from derive keep working.
from metewright.evidence import CAPACITY_SIGNAL_TYPES as CAPACITY_SIGNAL_TYPES
from metewright.evidence import CREDIT_SIGNAL_TYPE, capacity_signal_key, scan_observations
from metewright.evidence import METERED_SIGNAL_TYPES as METERED_SIGNAL_TYPES
from metewright.evidence import capacity_reading as capacity_reading
from metewright.predict import analyze_burn_rate
from metewright.source_trust import ADAPTER_FAILURE_CLASSES, signal_trust_label, strict_evidence_assessment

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
    "functional": 4,
    "probe": 4,
    "manual": 3,
    "observed-failure": 2,
    "inferred": 1,
}
# Use-it-or-lose-it credits (gh-154, vision class 2): a `credit_balance`
# signal carries `facts.remaining` and `facts.expires_at`. Expiry is
# independent of quota resets — `expires_at` is when capacity DISAPPEARS,
# `reset_at` is when it RETURNS — so credit states never feed reset_at and a
# lapsed/drained credit pool gates the seat even while a quota window still
# shows headroom.
CREDIT_GATE_STATES = {"expired", "exhausted"}
CONSTRAINED_REMAINING_RATIO = 0.2
# local_compute (gh-157): node-local GPU/CPU headroom as allocatable capacity.
# A node is `exhausted` when a measured resource has no headroom (or less than
# the declared `min_free_*` floor the bound model needs), `constrained` when
# headroom is at or below LOCAL_COMPUTE_CONSTRAINED_RATIO of total or the GPU
# is saturated, and `unknown` when nothing was measured (cold-start honesty:
# null facts are never read as free capacity).
LOCAL_COMPUTE_CONSTRAINED_RATIO = 0.2
LOCAL_COMPUTE_SATURATED_UTIL = 95.0
LOCAL_COMPUTE_RESOURCES = (
    ("free_vram_bytes", "total_vram_bytes", "min_free_vram_bytes"),
    ("free_mem_bytes", "total_mem_bytes", "min_free_mem_bytes"),
)

# Concurrency (parallel-session ceilings, vision #13 class 4) is a separate
# capacity class: it never participates in quota derivation, so session
# headroom can never fabricate quota availability. A full session ceiling
# only floors an otherwise-`available` seat at `constrained`; the quota-only
# state stays visible as `quota_state` and the ceiling as `concurrency`.
CONCURRENCY_SIGNAL_TYPE = "concurrency"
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
        parsed = _parse_iso_cached(value)
    except ValueError as exc:
        raise ValueError(f"{label} is not ISO-8601: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone: {value}")
    return parsed


@lru_cache(maxsize=262144)
def _parse_iso_cached(value: str) -> datetime:
    # Timestamps are re-parsed many times per request across the derivation
    # scans (derive_state, capacity grouping, topology, prediction). The parse
    # is a pure function of the string and datetimes are immutable, so memoize
    # it: this was the dominant CPU cost of status/metrics on large journals.
    # Bounded cache; lru_cache never caches exceptions, so invalid input still
    # raises on every call. Naive datetimes are returned unconverted so the
    # caller can raise its labelled error; aware ones are normalized to UTC.
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(timezone.utc)


def credit_state(facts, now: datetime | None = None) -> str:
    """Derived state of one credit_balance reading at `now`.

    - `expires_at` in the past → expired (credits evaporated)
    - `remaining` <= 0 → exhausted (credits spent)
    - `remaining` > 0 with a future `expires_at` → available
    - anything else (missing/invalid `expires_at` or `remaining`) → unknown:
      an undeclared expiry is never assumed to roll over.
    """
    now = now or utc_now()
    expires_at = facts.get("expires_at")
    remaining = facts.get("remaining")
    expires = None
    expiry_invalid = False
    if expires_at is not None:
        try:
            expires = parse_time(expires_at, "facts.expires_at")
        except ValueError:
            expiry_invalid = True
        else:
            if expires <= now:
                return "expired"
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) and remaining <= 0:
        return "exhausted"
    if expiry_invalid or expires is None or not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
        return "unknown"
    return "available"


def observation_state(observation, now: datetime | None = None):
    signal = observation["signal"]
    facts = signal.get("facts", {})
    if signal["type"] == CREDIT_SIGNAL_TYPE:
        # Credit expiry is not a window reset: never surface expires_at as reset_at.
        return credit_state(facts, now), None
    reset_at = facts.get("reset_at")
    if signal["type"] in METERED_SIGNAL_TYPES:
        reading = capacity_reading(observation)
        used, limit, reset_at = reading["used"], reading["limit"], reading["reset_at"]
        if used is None or limit is None or limit <= 0:
            return "unknown", reset_at
        if used >= limit:
            return "exhausted", reset_at
        if (limit - used) / limit <= CONSTRAINED_REMAINING_RATIO:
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
    if signal["type"] == "local_compute":
        return local_compute_state(facts), reset_at
    return "unknown", reset_at


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def local_compute_state(facts) -> str:
    """Derive a seat state from node-local compute headroom facts."""
    states = []
    for free_key, total_key, floor_key in LOCAL_COMPUTE_RESOURCES:
        free = _number(facts.get(free_key))
        if free is None:
            continue
        total = _number(facts.get(total_key))
        floor = _number(facts.get(floor_key))
        if free <= 0 or (floor is not None and free < floor):
            states.append("exhausted")
        elif total and total > 0 and free / total <= LOCAL_COMPUTE_CONSTRAINED_RATIO:
            states.append("constrained")
        else:
            states.append("available")
    if not states:
        return "unknown"
    gpu_util = _number(facts.get("gpu_util"))
    if gpu_util is not None and gpu_util >= LOCAL_COMPUTE_SATURATED_UTIL:
        states.append("constrained")
    return min(states, key=lambda state: STATE_RESTRICTION[state])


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


def derive_state(observations, now: datetime, _scan=None):
    derived = _derive_capacity_state(observations, now, _scan=_scan)
    return _apply_rate_limit_floor(derived, observations, now)


def _adapter_failures_by_source(scan):
    """Latest adapter-failure health row per probe.

    Evidence-bearing provider failures (`auth_expired`, quota/credit/rate
    states) remain ordinary capacity evidence. Adapter failures are different:
    a broken/misconfigured collector cannot affirm the old reading it failed to
    refresh. The failure is an invalidation watermark: older same-source
    capacity evidence is excluded permanently rather than coasting green until
    stale_after, and a later health success alone does not resurrect it — only
    fresh post-failure capacity evidence can support the seat again.
    """
    latest_failures = {}
    for row in scan.rows:
        if row.type != "collector_health":
            continue
        facts = row.facts
        if facts.get("status") == "ok" or facts.get("error_class") not in ADAPTER_FAILURE_CLASSES:
            continue
        source = row.observation.get("provenance", {}).get("source") or facts.get("probe")
        if not source:
            continue
        incumbent = latest_failures.get(source)
        if incumbent is None or row.observed_at >= incumbent.observed_at:
            latest_failures[source] = row
    return latest_failures


def _derive_capacity_state(observations, now: datetime, _scan=None):
    # `_scan` is internal: callers deriving several documents from the same
    # rows pass the one-pass annotation to avoid re-walking the journal.
    scan = _scan if _scan is not None else scan_observations(observations)
    adapter_failures = _adapter_failures_by_source(scan)
    invalidated_sources = set()
    refreshed_sources = set()

    def finish(result):
        degraded_sources = invalidated_sources - refreshed_sources
        return {**result, "degraded_sources": sorted(degraded_sources)}

    candidates = []
    for row in scan.capacity_rows:
        observation = row.observation
        observed_at = row.observed_at
        stale_after = row.stale_after
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > stale_after:
            continue
        source = observation.get("provenance", {}).get("source")
        failure = adapter_failures.get(source)
        state, reset_at = observation_state(observation, now)
        rate_evidence = observation["signal"]["type"] == "rate_limit" or (
            observation["signal"]["type"] == "failure_observation"
            and observation["signal"].get("facts", {}).get("error_class") == "rate_limited"
        )
        invalidatable = state == "available" or (state == "constrained" and not rate_evidence)
        if failure is not None and observed_at <= failure.observed_at and invalidatable:
            invalidated_sources.add(source)
            continue
        if failure is not None and observed_at > failure.observed_at:
            refreshed_sources.add(source)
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
        return finish({"state": "unknown", "reset_at": None, "basis": None, "selected": None, "conflict": False})
    gate = _credit_gate(candidates, now)
    if gate is not None:
        return finish(
            {
                "state": gate["state"],
                "reset_at": None,
                "basis": gate["basis"],
                "selected": gate["observation"],
                "conflict": False,
            }
        )
    budget_constraint = _cost_budget_constraint(candidates)
    if budget_constraint is not None and budget_constraint["state"] == "exhausted":
        return finish(
            {
                "state": "exhausted",
                "reset_at": budget_constraint["reset_at"],
                "basis": budget_constraint["basis"],
                "selected": budget_constraint["observation"],
                "conflict": False,
            }
        )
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
                return finish(
                    {
                        "state": "unknown",
                        "reset_at": None,
                        "basis": None,
                        "selected": None,
                        "conflict": True,
                    }
                )
        strongest_candidates = _collapse_disagreement(strongest_candidates, now)
    selected = min(strongest_candidates, key=lambda item: _selection_key(item, now))
    if (
        budget_constraint is not None
        and STATE_RESTRICTION[budget_constraint["state"]] < STATE_RESTRICTION[selected["state"]]
    ):
        selected = budget_constraint
    return finish(
        {
            "state": selected["state"],
            "reset_at": selected["reset_at"],
            "basis": selected["basis"],
            "selected": selected["observation"],
            "conflict": False,
        }
    )


def _cost_budget_constraint(candidates):
    """Latest degraded cost_budget reading that constrains the whole seat/key.

    Unlike grouped quota pools, a metered dollar cap is not alternative
    capacity: while its newest fresh reading is degraded, every use of that
    key is bounded by it even if a newer percent-quota reading has headroom.
    Readings within one budget meter are reduced newest-first so an older
    at-cap row cannot mask a newer post-reset/top-up reading.
    """
    by_meter = {}
    for item in candidates:
        if item["observation"]["signal"]["type"] != "cost_budget":
            continue
        key = capacity_signal_key(item["observation"]["signal"])
        by_meter.setdefault(key, []).append(item)
    latest = []
    for items in by_meter.values():
        rank = max((item["observed_at"], item["precedence"]) for item in items)
        leaders = [item for item in items if (item["observed_at"], item["precedence"]) == rank]
        # Equal-authority contradictory readings of the same meter are not
        # affirmative constraint evidence; the normal conflict path decides.
        if len({item["state"] for item in leaders}) == 1:
            latest.append(leaders[0])
    degraded = [item for item in latest if item["state"] in {"constrained", "exhausted"}]
    if not degraded:
        return None
    return min(degraded, key=lambda item: (STATE_RESTRICTION[item["state"]], -item["observed_at"].timestamp()))


def _credit_gate(candidates, now: datetime):
    """The credit pool that gates the seat, if a fresh one has lapsed/drained.

    Per credit pool (capacity_signal_key), only the newest fresh reading
    counts — a later top-up supersedes an earlier drained balance. If any
    pool's newest reading derives expired/exhausted, the seat is credit-gated
    regardless of quota-window headroom (gh-154 AC1); expired outranks
    exhausted.
    """
    by_pool = {}
    for item in candidates:
        if item["observation"]["signal"]["type"] != CREDIT_SIGNAL_TYPE:
            continue
        key = capacity_signal_key(item["observation"]["signal"])
        by_pool.setdefault(key, []).append(item)
    latest = {}
    for key, items in by_pool.items():
        rank = max((item["observed_at"], item["precedence"]) for item in items)
        leaders = [item for item in items if (item["observed_at"], item["precedence"]) == rank]
        # Equal-authority contradictory credit readings must fall through to
        # the normal conflict path; never let input order decide whether a
        # pool gates the seat.
        if len({item["state"] for item in leaders}) == 1:
            latest[key] = leaders[0]
    gated = [item for item in latest.values() if item["state"] in CREDIT_GATE_STATES]
    if not gated:
        return None
    return min(gated, key=lambda item: (STATE_RESTRICTION[item["state"]], -item["observed_at"].timestamp()))


def credit_pools_document(observations, now: datetime, _scan=None):
    """Latest reading per credit pool — expiry surfaced distinctly from reset.

    Each entry carries `expires_at` (capacity disappears) and never a
    `reset_at` (capacity returns), its derived `state` at `now`, seconds until
    expiry, and a `fresh` flag. Ordered soonest expiry first, unknown last.
    """
    scan = _scan if _scan is not None else scan_observations(observations)
    entries = []
    for row in latest_rows(scan):
        observation = row.observation
        signal = row.signal
        if signal["type"] != CREDIT_SIGNAL_TYPE:
            continue
        facts = row.facts
        observed_at = row.observed_at
        stale_after = row.stale_after
        expires_at = facts.get("expires_at")
        seconds_to_expiry = None
        if expires_at is not None:
            try:
                seconds_to_expiry = round((parse_time(expires_at, "facts.expires_at") - now).total_seconds(), 3)
            except ValueError:
                seconds_to_expiry = None
        state = credit_state(facts, now)
        entries.append(
            {
                "pool": str(facts.get("pool") or signal.get("unit") or "credits"),
                "unit": signal.get("unit"),
                "remaining": facts.get("remaining"),
                "expires_at": expires_at,
                "seconds_to_expiry": seconds_to_expiry,
                "state": state,
                "expiry": "expired" if state == "expired" else ("unknown" if expires_at is None else "pending"),
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
                "fresh": observed_at - now <= CLOCK_SKEW_TOLERANCE and now <= stale_after,
                "provenance": observation["provenance"],
            }
        )
    return sorted(
        entries,
        key=lambda entry: (
            entry["seconds_to_expiry"] is None,
            entry["seconds_to_expiry"] if entry["seconds_to_expiry"] is not None else 0.0,
            entry["pool"],
        ),
    )


def availability_projection(observations, now: datetime, _scan=None):
    """When does this seat return to `available`, per the evidence we hold?

    - available now → {"at": <now>, "basis": "currently_available"}
    - constrained/exhausted → the LATEST reset_at among fresh windows that
      derive to a degraded state: a seat is only as usable as its tightest
      window, so every degraded window must reset before it is available.
    - expired with a recoverable window (billing/credits failures still carry
      quota windows) → that reset; without one → manual re-auth.
    - unknown/no usable evidence → {"at": None, "basis": "insufficient_evidence"}
    """
    scan = _scan if _scan is not None else scan_observations(observations)
    derived = derive_state(observations, now, _scan=scan)
    state = derived["state"]
    if state == "available":
        return {"at": format_time(now), "basis": "currently_available"}
    selected = derived["selected"]
    if selected is not None and selected["signal"]["type"] == CREDIT_SIGNAL_TYPE:
        # Lapsed/drained credits never come back on a window reset. Unknown
        # credit evidence remains insufficient evidence rather than looking
        # like a known depletion.
        if state == "expired":
            return {"at": None, "basis": "credits_expired"}
        if state in {"constrained", "exhausted"}:
            return {"at": None, "basis": "credits_depleted"}
    degraded_resets = []
    for row in scan.capacity_rows:
        observation = row.observation
        observed_at = row.observed_at
        stale_after = row.stale_after
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > stale_after:
            continue
        signal_state, reset_at = observation_state(observation, now)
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


def _restriction(item):
    return (STATE_RESTRICTION.get(item["state"], STATE_RESTRICTION["unknown"]), item["basis"])


def _collapse_disagreement(candidates, now: datetime):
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
            rep = min((w for w in winners if w["state"] == best), key=lambda item: _selection_key(item, now))
    else:
        merged, rep = "unknown", winners[0]
    pseudo = {**rep, "state": merged}
    return [min(rest + [pseudo], key=_restriction)]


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


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def concurrency_signals(observations, now: datetime):
    """Fresh `concurrency` observations, latest per (unit, window, source)."""
    latest = {}
    for observation in observations:
        signal = observation["signal"]
        if signal["type"] != CONCURRENCY_SIGNAL_TYPE:
            continue
        observed_at = parse_time(observation["observed_at"], "observed_at")
        stale_after = parse_time(observation["stale_after"], "stale_after")
        if observed_at - now > CLOCK_SKEW_TOLERANCE or now > stale_after:
            continue
        key = (signal.get("unit"), (signal.get("window") or {}).get("kind"), observation["provenance"].get("source"))
        if key not in latest or observed_at >= parse_time(latest[key]["observed_at"], "observed_at"):
            latest[key] = observation
    return list(latest.values())


def lease_concurrency_observation(identity, max_concurrency, active_leases: int, now: datetime):
    """Derived-from-lease-count fallback: configured ceiling + live allocations.

    Produces the same `concurrency` signal a provider would report, so the
    seat derives identically with no provider probe support. Valid only at
    `now` (stale_after == observed_at) because lease counts change per call.
    """
    limit = _number(max_concurrency)
    if limit is None or limit < 0:
        return None
    provider, account, seat = identity
    stamp = format_time(now)
    return {
        "observation_id": None,
        "identity": {"provider": provider, "account": account, "seat": seat},
        "observed_at": stamp,
        "stale_after": stamp,
        "provenance": {
            "kind": "inferred",
            "source": "metewright-allocations",
            "detail": "seats[].capabilities.max_concurrency + active allocation leases",
        },
        "signal": {
            "type": CONCURRENCY_SIGNAL_TYPE,
            "unit": "concurrency",
            "window": None,
            "facts": {"active": active_leases, "limit": limit},
        },
    }


def concurrency_document(observations, now: datetime, derived_observation=None):
    """Session-ceiling view for one seat.

    Sources (all fresh): provider-reported/attested `concurrency` signals and
    the optional lease-derived fallback. When several sources quantify the
    ceiling, the tightest headroom wins. Stale or absent evidence yields
    `known: false` with null headroom — never fabricated headroom.
    """
    sources = concurrency_signals(observations, now)
    if derived_observation is not None:
        sources.append(derived_observation)
    quantified = []
    for observation in sources:
        facts = observation["signal"].get("facts", {})
        active, limit = _number(facts.get("active")), _number(facts.get("limit"))
        if active is None or limit is None:
            continue
        quantified.append((limit - active, observation, active, limit))
    if not quantified:
        return {
            "known": False,
            "active": None,
            "limit": None,
            "session_headroom": None,
            "full": False,
            "provenance": None,
            "observed_at": None,
            "stale_after": None,
        }
    headroom, observation, active, limit = min(
        quantified, key=lambda item: (item[0], -PROVENANCE_PRECEDENCE.get(item[1]["provenance"]["kind"], 0))
    )
    return {
        "known": True,
        "active": active,
        "limit": limit,
        "session_headroom": max(0, headroom),
        "full": active >= limit,
        "provenance": observation["provenance"],
        "observed_at": observation["observed_at"],
        "stale_after": observation["stale_after"],
    }


def apply_concurrency_floor(state: str, concurrency) -> str:
    """Sessions full ≠ quota gone: floor an `available` seat at `constrained`."""
    if concurrency and concurrency.get("full") and state == "available":
        return "constrained"
    return state


def window_label(signal) -> str:
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    base = str(facts.get("limit_kind") or facts.get("model") or window.get("duration") or window.get("kind") or "quota")
    if signal.get("type") == "cost_budget":
        currency = facts.get("currency") or signal.get("unit") or ""
        label = facts.get("label")
        base = f"budget {str(currency).lower()}".strip()
        return f"{base} · {label}" if label else base
    group = facts.get("group")
    if group:
        return f"{group} · {facts.get('bucket') or base}"
    return base


def quota_windows_document(observations, now: datetime, _scan=None):
    """Latest reading per quota window — every window surfaced, none dropped.

    One entry per distinct capacity-signal key (type/unit/window/limit_kind/
    model); each carries the window's own `reset_at`, its derived state, and
    a `fresh` flag so consumers can weight evidence. Stale readings are
    retained for visibility but flagged `fresh: false`. Ordered by upcoming
    reset (soonest first, unknown last), then signal identity — a fully
    deterministic order.
    """
    scan = _scan if _scan is not None else scan_observations(observations)
    entries = []
    for row in latest_rows(scan):
        observation = row.observation
        signal = row.signal
        if signal["type"] not in METERED_SIGNAL_TYPES:
            continue
        observed_at = row.observed_at
        stale_after = row.stale_after
        facts = row.facts
        reading = capacity_reading(observation)
        used = reading["used"]
        limit = reading["limit"]
        remaining = limit - used if used is not None and limit is not None else None
        state, _ = observation_state(observation)
        entries.append(
            (
                row.cap_key,
                {
                    "window_label": window_label(signal),
                    **({"signal_type": signal["type"]} if signal["type"] != "quota_usage" else {}),
                    "unit": reading["unit"],
                    "window": signal.get("window"),
                    "used": used,
                    "limit": limit,
                    "remaining": remaining,
                    "state": state,
                    "reset_at": reading["reset_at"],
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


def latest_rows(scan):
    """Latest row per capacity key in the canonical sorted order.

    The reduction itself happens once inside the scan with the historical
    tie semantics (a later-or-equal observed_at replaces the incumbent, so
    ties go to the later row in original iteration order).
    """
    return sorted(
        scan.latest_by_key.values(),
        key=lambda row: (row.observed_at, row.observation["observation_id"]),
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


def latest_capacity_signals(observations, _scan=None):
    scan = _scan if _scan is not None else scan_observations(observations)
    return [row.observation for row in latest_rows(scan)]


def inference_provenance(detail):
    return {"kind": "inferred", "source": "metewright-derivation", "detail": detail}


def snapshot_document(identity, observations, now: datetime, concurrency_fallback=None, _scan=None):
    scan = _scan if _scan is not None else scan_observations(observations)
    derived = derive_state(observations, now, _scan=scan)
    concurrency = concurrency_document(observations, now, concurrency_fallback)
    seat_state = apply_concurrency_floor(derived["state"], concurrency)
    signals = []
    for row in latest_rows(scan):
        observation = row.observation
        signal = row.signal
        support = signal_trust_label(observation)
        signals.append(
            {
                "type": signal["type"],
                "unit": signal.get("unit") or "unknown",
                "window": signal.get("window"),
                "facts": signal.get("facts", {}),
                "provenance": observation["provenance"],
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
                "source_trust": {
                    "decision_class": support["decision_class"],
                    "strict_eligible": support["strict_eligible"],
                    "verified_at": support["verified_at"],
                },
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
    observed_times = [row.observed_at for row in scan.capacity_rows]
    # Signals retain stale readings for visibility; the snapshot's validity
    # horizon must come only from evidence that is fresh right now, or a
    # retained stale signal pins the seat stale forever.
    fresh_signal_stale_times = [
        stale_after
        for item in signals
        if (stale_after := parse_time(item["stale_after"], "stale_after")) > now
        and parse_time(item["observed_at"], "observed_at") - now <= CLOCK_SKEW_TOLERANCE
    ]
    if seat_state != derived["state"]:
        # The session ceiling, not quota, is what constrains the seat now.
        state_provenance = concurrency["provenance"]
        state_observed_at = concurrency["observed_at"]
        state_stale_after = concurrency["stale_after"]
        availability = {"at": None, "basis": "session_ceiling"}
    else:
        availability = availability_projection(observations, now, _scan=scan)
    strict_evidence = strict_evidence_assessment(selected)
    if derived["conflict"]:
        strict_evidence = {
            "strict_eligible": False,
            "decision_class": strict_evidence.get("decision_class"),
            "reason": "conflicting same-scope authoritative evidence",
        }
    provider, account, seat = identity
    return {
        "schema_version": "metewright.snapshot.v1",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "topology": topology_for(observations, _scan=scan),
        },
        "state": {
            "value": seat_state,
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
        "quota_state": derived["state"],
        "strict_evidence": strict_evidence,
        "degraded_sources": derived.get("degraded_sources", []),
        "constraint": "concurrency" if seat_state != derived["state"] else None,
        "concurrency": concurrency,
        "windows": quota_windows_document(observations, now, _scan=scan),
        "credits": credit_pools_document(observations, now, _scan=scan),
        "rate_limits": rate_limit_windows_document(observations, now),
        "signals": signals,
        "availability": availability,
        "prediction": analyze_burn_rate(observations, now, _scan=scan)["prediction"],
        "observed_at": format_time(max(observed_times)) if observed_times else format_time(now),
        "stale_after": format_time(min(fresh_signal_stale_times)) if fresh_signal_stale_times else format_time(now),
    }


def topology_for(observations, _scan=None):
    scan = _scan if _scan is not None else scan_observations(observations)
    # scan.topology is the precomputed final ordering; copy the entries so
    # callers receive the fresh mutable dicts the contract always returned.
    return [dict(entry) for entry in scan.topology]


def _signal_is_fresh(signal, now: datetime) -> bool:
    # Same rule derive_state applies before it lets an observation count.
    return (
        now <= parse_time(signal["stale_after"], "signal.stale_after")
        and parse_time(signal["observed_at"], "signal.observed_at") - now <= CLOCK_SKEW_TOLERANCE
    )


def freshness_document(snapshot, now: datetime):
    observed_at = parse_time(snapshot["observed_at"], "snapshot.observed_at")
    evidence_count = len(snapshot["signals"])
    # Stale signals stay in the snapshot for visibility, so the answer is fresh
    # only when a signal is fresh right now. The snapshot's stale_after cannot
    # carry this: with no fresh signal it falls back to `now`, and `now <= now`
    # would read as fresh.
    fresh = any(_signal_is_fresh(signal, now) for signal in snapshot["signals"])
    return {
        "fresh": fresh,
        "stale": not fresh,
        "age_seconds": max(0.0, (now - observed_at).total_seconds()) if evidence_count else None,
        "evidence_count": evidence_count,
        "stale_after": snapshot["stale_after"],
    }
