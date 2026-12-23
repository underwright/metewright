"""Read-side time-series and point-in-time reconstruction documents.

Backs the `/v1/seats`, `/v1/seats/{provider}/{seat}/series`, `/v1/snapshots`,
and `/v1/history` endpoints (gh-110). All functions are read-only and operate
on the journal plus `observation_rollups` — raw rows cover the retention
window, rollups cover whatever was pruned before it.
"""

import bisect

from metewright.derive import (
    CAPACITY_SIGNAL_TYPES,
    METERED_SIGNAL_TYPES,
    capacity_reading,
    capacity_signal_key,
    format_time,
    group_observations,
    observation_state,
    parse_time,
    snapshot_document,
    utc_now,
    window_label,
)
from metewright.service import seat_config_map, status_document

MAX_SNAPSHOT_POINTS = 240


def parse_range_param(value, label):
    """Parse an ISO-8601 range bound; raises ValueError on malformed input."""
    if value is None:
        return None
    try:
        return parse_time(value, label)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc


def parse_bucket_seconds(value):
    """Optional `bucket` downsample interval: 15m, 1h, 1d or ISO-8601 (PT6H)."""
    if value is None:
        return None
    from metewright.api import DURATION_PATTERN, ISO_DURATION_PATTERN

    match = ISO_DURATION_PATTERN.fullmatch(value) or DURATION_PATTERN.fullmatch(value)
    if not match or not any(match.groupdict().values()):
        raise ValueError("bucket must be a duration such as 1h or PT6H")
    parts = {name: float(number) if number else 0.0 for name, number in match.groupdict().items()}
    seconds = (
        parts.get("days", 0.0) * 86400
        + parts.get("hours", 0.0) * 3600
        + parts.get("minutes", 0.0) * 60
        + parts.get("seconds", 0.0)
    )
    if seconds <= 0:
        raise ValueError("bucket must be a positive duration")
    return int(seconds)


def seats_document(store, config):
    """`/v1/seats` — configured + observed identities with current state."""
    status = status_document(store, config)
    seats = [
        {
            "identity": seat["identity"],
            "state": seat["state"],
            "reset_at": seat["reset_at"],
            "windows": seat.get("windows", []),
            "capabilities": seat.get("capabilities"),
            "plan": seat.get("plan"),
            "disabled": seat.get("disabled", False),
            "source": seat.get("source"),
            "freshness": seat["freshness"],
            "latest_observed_at": seat["latest_observed_at"],
        }
        for seat in status["seats"]
    ]
    return {
        "schema_version": "metewright.seats.v1",
        "generated_at": status["generated_at"],
        "seat_count": len(seats),
        "seats": seats,
    }


def _series_key(signal):
    """Stable series identifier: limit_kind/model when present, else window."""
    facts = signal.get("facts", {})
    return facts.get("limit_kind") or facts.get("model") or window_label(signal)


def _series_point(observation):
    reading = capacity_reading(observation)
    used = reading["used"]
    limit = reading["limit"]
    remaining = limit - used if used is not None and limit is not None else None
    state, _ = observation_state(observation)
    return {
        "observed_at": observation["observed_at"],
        "used": used,
        "limit": limit,
        "remaining": remaining,
        "reset_at": reading["reset_at"],
        "state": state,
        "provenance": observation["provenance"],
    }


def _downsample(points, bucket_seconds, origin):
    """Keep the last point per `bucket_seconds` bucket measured from `origin`."""
    if not bucket_seconds:
        return points
    buckets = {}
    for point in points:
        index = int((parse_time(point["observed_at"], "observed_at") - origin).total_seconds() // bucket_seconds)
        buckets[index] = point
    return [buckets[index] for index in sorted(buckets)]


def _rollup_point(row):
    limit = row.get("limit_value")
    last_used = row.get("last_used")
    remaining = limit - last_used if isinstance(last_used, (int, float)) and isinstance(limit, (int, float)) else None
    return {
        "observed_at": row.get("last_observed_at"),
        "day": row.get("day"),
        "used": last_used,
        "min_used": row.get("min_used"),
        "max_used": row.get("max_used"),
        "limit": limit,
        "remaining": remaining,
        "reset_at": None,
        "state": None,
        "observation_count": row.get("observation_count"),
        "provenance": {"kind": "inferred", "source": "metewright-rollup"},
    }


def series_document(store, provider, account, seat, window_filter=None, from_dt=None, to_dt=None, bucket_seconds=None):
    """`/v1/seats/{provider}/{seat}/series` — one series per quota window.

    Raw journal points cover the live retention window. When `from_dt` precedes
    the oldest raw quota reading, daily `observation_rollups` rows fill the gap
    (source: "rollup") so long-range queries don't silently truncate.
    """
    observations = store.observations_for_identity(provider, account, seat)
    quota = [o for o in observations if o["signal"]["type"] in METERED_SIGNAL_TYPES]
    if from_dt is not None:
        quota = [o for o in quota if parse_time(o["observed_at"], "observed_at") >= from_dt]
    if to_dt is not None:
        quota = [o for o in quota if parse_time(o["observed_at"], "observed_at") <= to_dt]

    grouped = {}
    for observation in quota:
        signal = observation["signal"]
        if (
            window_filter
            and _series_key(signal) != window_filter
            and (signal.get("window") or {}).get("kind") != window_filter
        ):
            continue
        key = capacity_signal_key(signal)
        grouped.setdefault(key, []).append(observation)

    series = []
    for key, items in grouped.items():
        signal = items[0]["signal"]
        points = [_series_point(observation) for observation in items]
        if bucket_seconds and points:
            origin = from_dt or parse_time(points[0]["observed_at"], "observed_at")
            points = _downsample(points, bucket_seconds, origin)
        series.append(
            {
                "key": _series_key(signal),
                "window_label": window_label(signal),
                **({"signal_type": signal["type"]} if signal["type"] != "quota_usage" else {}),
                "unit": capacity_reading(items[0])["unit"],
                "window": signal.get("window"),
                "source": "journal",
                "point_count": len(points),
                "points": points,
            }
        )

    rollup_series = []
    if from_dt is not None:
        earliest_raw = min((parse_time(o["observed_at"], "observed_at") for o in quota), default=None)
        cutoff_day = earliest_raw.date().isoformat() if earliest_raw else (to_dt or from_dt).date().isoformat()
        from_day = from_dt.date().isoformat()
        if from_day < cutoff_day or earliest_raw is None:
            to_day = to_dt.date().isoformat() if to_dt else None
            rollups = store.rollups_for_identity(
                provider, account, seat, from_day, cutoff_day if earliest_raw else to_day
            )
            rollup_groups = {}
            for row in rollups:
                if window_filter and row.get("window_kind") != window_filter:
                    continue
                rkey = (row.get("unit"), row.get("window_kind"))
                rollup_groups.setdefault(rkey, []).append(row)
            for (unit, wkind), rows in rollup_groups.items():
                rows = sorted(rows, key=lambda r: r.get("day") or "")
                rollup_series.append(
                    {
                        "key": wkind or "rollup",
                        "window_label": wkind or "rollup",
                        "unit": unit,
                        "window": {"kind": wkind, "duration": None},
                        "source": "rollup",
                        "point_count": len(rows),
                        "points": [_rollup_point(row) for row in rows],
                    }
                )

    series.extend(rollup_series)
    series.sort(key=lambda item: (item["key"], item["source"]))
    return {
        "schema_version": "metewright.series.v1",
        "identity": {"provider": provider, "account": account, "seat": seat},
        "from": format_time(from_dt) if from_dt else None,
        "to": format_time(to_dt) if to_dt else None,
        "bucket_seconds": bucket_seconds,
        "series": series,
    }


def _timed_group(journal):
    """Group observations by identity as (times, observations, stale_times)
    sorted by observed_at — timestamps parsed once, enabling bisect lookups."""
    grouped = group_observations(journal)
    timed = {}
    for key, observations in grouped.items():
        pairs = sorted(
            (
                (
                    parse_time(o["observed_at"], "observed_at"),
                    parse_time(o["stale_after"], "stale_after"),
                    o,
                )
                for o in observations
            ),
            key=lambda pair: pair[0],
        )
        timed[key] = ([dt for dt, _, _ in pairs], [o for _, _, o in pairs], [st for _, st, _ in pairs])
    return timed


def _active_seat_configs(store, config):
    """seat_config_map rows pre-parsed for instant comparisons (fetched once)."""
    rows = []
    for key, row in seat_config_map(store, config).items():
        registered = row.get("registered_at") or row.get("created_at")
        updated = row.get("updated_at")
        rows.append(
            {
                "key": key,
                "disabled": row["disabled"],
                "registered_dt": parse_time(registered, "registered_at") if registered else None,
                "updated_dt": parse_time(updated, "updated_at") if updated else None,
            }
        )
    return rows


def _fleet_snapshot_at(seat_configs, timed, at):
    """Fleet state reconstructed at instant `at` (freshest-prior evidence).

    `timed` is the per-identity (times, observations) index from _timed_group;
    registry seats join once registered and drop out only at/after disable time.
    """
    active_keys = set()
    for row in seat_configs:
        if row["registered_dt"] and row["registered_dt"] > at:
            continue
        if row["disabled"] and row["updated_dt"] and row["updated_dt"] <= at:
            continue
        active_keys.add(row["key"])
    seats = []
    for key in sorted(set(timed) | active_keys):
        provider, account, seat = key
        times, observations = timed.get(key, ([], []))[:2]
        prior = observations[: bisect.bisect_right(times, at)]
        snapshot = snapshot_document(key, prior, at)
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": snapshot["state"]["value"],
                "reset_at": snapshot["reset_at"]["value"],
                "windows": snapshot.get("windows", []),
                "credits": snapshot.get("credits", []),
                "availability": snapshot["availability"],
            }
        )
    return seats


def snapshots_document(store, config, at=None, from_dt=None, to_dt=None):
    """`/v1/snapshots` — fleet state at an instant, or across a range.

    `at` returns the single point-in-time reconstruction nearest that instant
    (all observations with observed_at <= at). A `from`/`to` range evaluates
    the fleet at every distinct observation time in the window, downsampled to
    MAX_SNAPSHOT_POINTS evenly spaced instants when denser.
    """
    journal = [entry["observation"] for entry in store.journal()]
    timed = _timed_group(journal)
    if to_dt is not None:
        timed = {
            key: (
                times[: bisect.bisect_right(times, to_dt)],
                observations[: bisect.bisect_right(times, to_dt)],
                stale[: bisect.bisect_right(times, to_dt)],
            )
            for key, (times, observations, stale) in timed.items()
        }
    seat_configs = _active_seat_configs(store, config)

    if at is not None:
        seats = _fleet_snapshot_at(seat_configs, timed, at)
        return {
            "schema_version": "metewright.fleet-snapshot.v1",
            "generated_at": format_time(utc_now()),
            "at": format_time(at),
            "seats": seats,
        }

    instants = sorted(
        {
            time
            for times, _, _ in timed.values()
            for time in times
            if (from_dt is None or time >= from_dt) and (to_dt is None or time <= to_dt)
        }
    )
    if len(instants) > MAX_SNAPSHOT_POINTS:
        stride = (len(instants) - 1) / (MAX_SNAPSHOT_POINTS - 1)
        instants = sorted({instants[round(i * stride)] for i in range(MAX_SNAPSHOT_POINTS)})
    # Sweep instants ascending. Per seat we carry forward an incremental view:
    # `latest` = freshest observation per capacity-signal key, `fresh` = capacity
    # observations whose stale_after still covers the current instant. The union
    # is exactly the subset snapshot_document consults (latest_capacity_signals +
    # fresh candidates), so the result is identical to deriving over full history
    # — at O(new evidence) cost per instant instead of O(history). Rows are NOT
    # reused across instants: evidence ages out between instants even when no new
    # observations arrive, and fields like availability.at are instant-relative.
    key_state = {}
    snapshots = []
    for instant in instants:
        seats = []
        active_keys = set()
        for cfg in seat_configs:
            if cfg["registered_dt"] and cfg["registered_dt"] > instant:
                continue
            if cfg["disabled"] and cfg["updated_dt"] and cfg["updated_dt"] <= instant:
                continue
            active_keys.add(cfg["key"])
        for key in sorted(set(timed) | active_keys):
            provider, account, seat = key
            times, observations, stale = timed.get(key, ([], [], []))
            index = bisect.bisect_right(times, instant)
            state = key_state.setdefault(key, {"ptr": 0, "latest": {}, "fresh": []})
            for obs, stale_at in zip(observations[state["ptr"] : index], stale[state["ptr"] : index]):
                if obs["signal"]["type"] in CAPACITY_SIGNAL_TYPES:
                    state["latest"][capacity_signal_key(obs["signal"])] = obs
                    state["fresh"].append((obs, stale_at))
            state["ptr"] = index
            fresh = [(o, st) for o, st in state["fresh"] if st >= instant]
            state["fresh"] = fresh
            subset = {o["observation_id"]: o for o, _ in fresh}
            for o in state["latest"].values():
                subset.setdefault(o["observation_id"], o)
            prior = sorted(subset.values(), key=lambda o: o["observed_at"])
            snapshot = snapshot_document(key, prior, instant)
            seat_row = {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": snapshot["state"]["value"],
                "reset_at": snapshot["reset_at"]["value"],
                "windows": snapshot.get("windows", []),
                "credits": snapshot.get("credits", []),
                "availability": snapshot["availability"],
            }
            seats.append(seat_row)
            state["row"] = seat_row
        snapshots.append({"at": format_time(instant), "seats": seats})
    return {
        "schema_version": "metewright.fleet-snapshots.v1",
        "from": format_time(from_dt) if from_dt else None,
        "to": format_time(to_dt) if to_dt else None,
        "count": len(snapshots),
        "snapshots": snapshots,
    }


def history_document(store, provider=None, seat=None, account=None, signal_type=None, from_dt=None, to_dt=None):
    """`/v1/history` — raw observation export, parity with `metewright history`.

    Operator notes posted via `/v1/observations/annotate` ride along as an
    `annotations` list so timeline views render events, not just curves.
    """
    annotations = store.observation_annotations()
    readings = []
    for entry in store.journal():
        observation = entry["observation"]
        identity = observation.get("identity", {})
        signal = observation.get("signal", {})
        if provider and identity.get("provider") != provider:
            continue
        if seat and identity.get("seat") != seat:
            continue
        if account is not None and identity.get("account") != account:
            continue
        if signal_type and signal.get("type") != signal_type:
            continue
        observed = parse_time(observation["observed_at"], "observed_at")
        if from_dt and observed < from_dt:
            continue
        if to_dt and observed > to_dt:
            continue
        facts = signal.get("facts", {})
        reading = capacity_reading(observation)
        readings.append(
            {
                "observed_at": observation["observed_at"],
                "observation_id": observation["observation_id"],
                "annotations": annotations.get(observation["observation_id"], []),
                "identity": {
                    "provider": identity.get("provider"),
                    "account": identity.get("account"),
                    "seat": identity.get("seat"),
                },
                "provenance": observation.get("provenance"),
                "unit": reading["unit"] if reading is not None else signal.get("unit"),
                "window": signal.get("window"),
                "window_label": window_label(signal),
                "used": reading["used"] if reading is not None else facts.get("used"),
                "limit": reading["limit"] if reading is not None else facts.get("limit"),
                "reset_at": reading["reset_at"] if reading is not None else facts.get("reset_at"),
                "facts": facts,
            }
        )
    return {
        "schema_version": "metewright.history.v1",
        "generated_at": format_time(utc_now()),
        "filters": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "type": signal_type,
            "since": format_time(from_dt) if from_dt else None,
            "until": format_time(to_dt) if to_dt else None,
        },
        "count": len(readings),
        "readings": readings,
    }
