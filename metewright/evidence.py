"""One-pass scan of immutable observation rows, shared by derivation consumers.

The derive/predict layer historically re-scanned each seat's journal once per
consumer — state derivation, capacity-signal selection, quota windows, credit
pools, topology, burn-rate grouping, availability — roughly eight passes per
seat per request, each re-parsing timestamps and re-extracting keys (gh-172).
`scan_observations` annotates every row exactly once with everything that is
time-independent; consumers then reduce over the annotations instead of
re-walking raw payloads.

The scan is a pure function of the rows: journal rows are immutable by
construction (the store enforces append-only observations), so an annotation
can never disagree with the row it wraps. All `now`-dependent logic — state
derivation, freshness, projection — stays in the consumers.

This module sits below derive/predict in the dependency order: it imports
nothing from them. `capacity_signal_key`, `CAPACITY_SIGNAL_TYPES`, and
`CREDIT_SIGNAL_TYPE` live here so the scan can key rows without a circular
import; derive re-exports them for backwards compatibility.
"""

import threading
from datetime import datetime, timezone
from functools import lru_cache

METERED_SIGNAL_TYPES = {"quota_usage", "cost_budget"}
CAPACITY_SIGNAL_TYPES = {
    "quota_usage",
    "cost_budget",
    "failure_observation",
    "seat_state",
    "credit_balance",
    "local_compute",
}
CREDIT_SIGNAL_TYPE = "credit_balance"

# Provenance authority for same-scope reconciliation. Freshness remains the
# primary ordering; this rank breaks exact-timestamp ties so an authoritative
# reading is the canonical latest row even when a lower-authority duplicate was
# journaled later (gh-200, paper §4.3).
PROVENANCE_PRECEDENCE = {
    "official-api": 5,
    "functional": 4,
    "probe": 4,
    "manual": 3,
    "observed-failure": 2,
    "inferred": 1,
}


def _latest_rank(row):
    return (row.observed_at, row.provenance_precedence, row.index)


def _replaces_latest(row, incumbent):
    return _latest_rank(row) >= _latest_rank(incumbent)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def capacity_reading(observation):
    """Normalize a metered capacity signal to used/limit/reset_at/unit."""
    signal = observation["signal"]
    facts = signal.get("facts") or {}
    if signal["type"] == "quota_usage":
        return {
            "used": _number(facts.get("used")),
            "limit": _number(facts.get("limit")),
            "reset_at": facts.get("reset_at"),
            "unit": signal.get("unit"),
            "signal_type": "quota_usage",
        }
    if signal["type"] == "cost_budget":
        currency = facts.get("currency") or signal.get("unit")
        return {
            "used": _number(facts.get("spent")),
            "limit": _number(facts.get("cap")),
            "reset_at": facts.get("reset_at"),
            "unit": currency.lower() if isinstance(currency, str) else currency,
            "signal_type": "cost_budget",
        }
    return None


def metered_view(observation):
    """Project cost_budget onto the quota_usage shape used by burn-rate math."""
    signal = observation["signal"]
    if signal["type"] == "quota_usage":
        return observation
    reading = capacity_reading(observation)
    if reading is None:
        return None
    facts = {
        **(signal.get("facts") or {}),
        "used": reading["used"],
        "limit": reading["limit"],
        "reset_at": reading["reset_at"],
    }
    return {**observation, "signal": {**signal, "unit": reading["unit"], "facts": facts}}


def capacity_signal_key(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    if signal["type"] == "quota_usage":
        window_identity = (facts.get("limit_kind"), facts.get("model"))
    elif signal["type"] == "cost_budget":
        currency = facts.get("currency") or signal.get("unit")
        currency = currency.lower() if isinstance(currency, str) else None
        return (signal["type"], currency, window.get("kind"), window.get("duration"), facts.get("label"), None)
    elif signal["type"] == CREDIT_SIGNAL_TYPE:
        # Credit grants are not quota windows; do not let a producer's
        # null/unknown/billing_period window representation split one pool.
        return (signal["type"], signal.get("unit"), None, None, facts.get("pool"), None)
    else:
        window_identity = (None, None)
    return (signal["type"], signal.get("unit"), window.get("kind"), window.get("duration"), *window_identity)


def quota_signal_key(signal):
    """Window-shaped series key for burn-rate grouping of metered rows.

    Single source of truth for the grouping predict.grouped_quota applies;
    lives here so the scan can bucket rows without importing predict.
    """
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    return (
        signal.get("unit"),
        window.get("kind"),
        window.get("duration"),
        facts.get("limit_kind"),
        facts.get("model"),
    )


def metered_series_key(signal):
    key = quota_signal_key(signal)
    if signal["type"] == "cost_budget":
        return (signal["type"], *key, (signal.get("facts") or {}).get("label"))
    return key


@lru_cache(maxsize=262144)
def _parse_iso_cached(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(timezone.utc)


class Row:
    """One observation plus its time-independent annotation.

    `observed_at`/`stale_after` are the parsed datetimes; the raw strings stay
    on `observation`. `cap_key` is the capacity-signal key for capacity rows,
    None otherwise. Parsing is eager: rows reaching derivation were schema
    validated at ingest, so invalid input raising here matches the consumers
    that would have raised on the same fields.
    """

    __slots__ = (
        "observation",
        "index",
        "type",
        "is_capacity",
        "observed_at",
        "stale_after",
        "signal",
        "facts",
        "cap_key",
        "metered_observation",
        "quota_series_key",
        "quota_numeric",
        "reset_at",
        "observer_node",
        "observer_harness",
        "provenance_precedence",
    )

    def __init__(self, observation, index):
        signal = observation["signal"]
        facts = signal.get("facts", {})
        signal_type = signal["type"]
        self.observation = observation
        self.index = index
        self.provenance_precedence = PROVENANCE_PRECEDENCE.get((observation.get("provenance") or {}).get("kind"), 0)
        self.type = signal_type
        self.is_capacity = signal_type in CAPACITY_SIGNAL_TYPES
        self.observed_at = _parse_iso_cached(observation["observed_at"])
        self.stale_after = _parse_iso_cached(observation["stale_after"])
        self.signal = signal
        self.facts = facts
        self.cap_key = capacity_signal_key(signal) if self.is_capacity else None
        self.metered_observation = metered_view(observation) if signal_type in METERED_SIGNAL_TYPES else None
        if self.metered_observation is not None:
            metered_signal = self.metered_observation["signal"]
            metered_facts = metered_signal.get("facts", {})
            self.quota_series_key = metered_series_key(metered_signal)
            self.quota_numeric = isinstance(metered_facts.get("used"), (int, float)) and isinstance(
                metered_facts.get("limit"), (int, float)
            )
            reset_at = metered_facts.get("reset_at")
            self.reset_at = _parse_iso_cached(reset_at) if reset_at else None
        else:
            self.quota_series_key = None
            self.quota_numeric = False
            self.reset_at = None
        observer = observation["identity"].get("observer") or {}
        self.observer_node = observer.get("node")
        self.observer_harness = observer.get("harness")


class Scan:
    """Annotated digest of one seat's observations, in original row order.

    `latest_by_key` is the canonical latest-per-capacity-key reduction:
    freshness is primary, exact-timestamp ties are broken by provenance
    authority, and equal-authority ties go to the later journal row. That is
    the same reconciliation order the strict observation contract documents.

    `quota_groups`, `topology`, and `reset_times` are the pure row-function
    reductions behind burn-rate grouping, observer topology, and cadence
    learning — hoisted here so they are computed once per row ever instead of
    once per request. They depend only on row content, never on the request
    clock.

    Instances are immutable once published: incremental extension copies the
    row lists rather than mutating, so a scan handed to one request thread is
    never altered underneath it.
    """

    __slots__ = (
        "rows",
        "capacity_rows",
        "quota_rows",
        "latest_by_key",
        "quota_groups",
        "topology",
        "reset_times",
        "topology_state",
    )

    def __init__(self, rows):
        self.rows = rows
        self.capacity_rows = [row for row in rows if row.is_capacity]
        self.quota_rows = [row for row in rows if row.type in METERED_SIGNAL_TYPES]
        latest = {}
        for row in self.capacity_rows:
            incumbent = latest.get(row.cap_key)
            if incumbent is None or _replaces_latest(row, incumbent):
                latest[row.cap_key] = row
        self.latest_by_key = latest
        groups = {}
        for row in self.quota_rows:
            if row.quota_numeric:
                groups.setdefault(row.quota_series_key, []).append(row)
        self.quota_groups = {}
        for key, members in groups.items():
            # Rows arrive in journal order, which is not sorted per series;
            # the stable sort keys are the same timestamps the consumers used.
            members.sort(key=lambda row: row.observed_at)
            self.quota_groups[key] = tuple(member.metered_observation for member in members)
        self.reset_times = {row.reset_at for row in self.quota_rows if row.reset_at is not None}
        state = {}
        for row in rows:
            _topology_fold(state, row)
        self.topology_state = state
        self.topology = _topology_final(state)

    def extended(self, observations, start_index):
        """A new Scan with the given additional rows appended at the end.

        Every reduction is a sequential fold, so reducing the cached prefix
        and then the new rows is exactly equivalent to reducing the
        concatenation in one pass. Series-group ordering is preserved because
        a row that sorts at the end of the seat's (observed_at, sequence)
        journal ordering — the only position extension ever appends at — has
        an observed_at at least as large as every existing row's, and ties
        carry the highest sequence, matching the stable-sort outcome of a
        full rebuild.
        """
        new_rows = [Row(observation, start_index + offset) for offset, observation in enumerate(observations)]
        scan = Scan.__new__(Scan)
        scan.rows = self.rows + new_rows
        scan.capacity_rows = self.capacity_rows + [row for row in new_rows if row.is_capacity]
        scan.quota_rows = self.quota_rows + [row for row in new_rows if row.type in METERED_SIGNAL_TYPES]
        latest = dict(self.latest_by_key)
        groups = {key: list(members) for key, members in self.quota_groups.items()}
        reset_times = set(self.reset_times)
        state = {key: dict(entry) for key, entry in self.topology_state.items()}
        for row in new_rows:
            if row.is_capacity:
                incumbent = latest.get(row.cap_key)
                if incumbent is None or _replaces_latest(row, incumbent):
                    latest[row.cap_key] = row
            if row.type in METERED_SIGNAL_TYPES:
                if row.quota_numeric:
                    groups.setdefault(row.quota_series_key, []).append(row.metered_observation)
                if row.reset_at is not None:
                    reset_times.add(row.reset_at)
            _topology_fold(state, row)
        scan.latest_by_key = latest
        scan.quota_groups = {key: tuple(members) for key, members in groups.items()}
        scan.reset_times = reset_times
        scan.topology_state = state
        scan.topology = _topology_final(state)
        return scan


def _topology_fold(state, row):
    """One step of the topology reduction, exactly mirroring the historical
    topology_for loop: first row for a (node, harness) seeds the entry, and a
    later-or-equal observed_at replaces provenance (ties go to the later row).
    """
    node = row.observer_node
    harness = row.observer_harness
    if not node or not harness:
        return
    key = (node, harness)
    observation = row.observation
    existing = state.setdefault(
        key,
        {
            "node": node,
            "harness": harness,
            "roles": ["observer"],
            "provenance": observation["provenance"],
            "_latest": observation["observed_at"],
            "_latest_dt": row.observed_at,
        },
    )
    if row.observed_at >= existing["_latest_dt"]:
        existing["provenance"] = observation["provenance"]
        existing["_latest"] = observation["observed_at"]
        existing["_latest_dt"] = row.observed_at


def _topology_final(state):
    result = []
    for item in state.values():
        item = dict(item)
        item.pop("_latest", None)
        item.pop("_latest_dt", None)
        result.append(item)
    return sorted(result, key=lambda item: (item["node"], item["harness"]))


def scan_observations(observations):
    return Scan([Row(observation, index) for index, observation in enumerate(observations)])


class ScanCache:
    """Incremental per-seat scan cache for the serving path (gh-172).

    Journal rows are immutable and the only mutations are appends and
    age-based pruning (which deletes a seat's oldest rows first), so a cached
    scan stays valid as rows arrive and can be extended incrementally instead
    of re-annotating the whole journal on every request. Validity is verified
    per request with object-identity sentinels: the first cached row and the
    cached boundary row must be the same objects in the fresh fetch. The store
    serves rows through its immutable-payload cache, so identity implies
    content; any mismatch — pruning, backfilled mid-order inserts, a rebuilt
    payload cache, a different store in tests — falls back to a full rebuild,
    which is always correct.

    Cost in the steady state: two object comparisons per seat per request.
    """

    def __init__(self):
        self._entries = {}
        self._lock = threading.RLock()

    def scan_for(self, key, observations):
        count = len(observations)
        if count == 0:
            return scan_observations(observations)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                scan, cached_count = entry
                if (
                    cached_count <= count
                    and cached_count > 0
                    and observations[0] is scan.rows[0].observation
                    and observations[cached_count - 1] is scan.rows[cached_count - 1].observation
                ):
                    if count == cached_count:
                        return scan
                    extended = scan.extended(observations[cached_count:], cached_count)
                    self._entries[key] = (extended, count)
                    return extended
            scan = scan_observations(observations)
            self._entries[key] = (scan, count)
            return scan
