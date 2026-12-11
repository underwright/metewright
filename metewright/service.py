from metewright.derive import CAPACITY_SIGNAL_TYPES, freshness_document, parse_time, snapshot_document
from metewright.derive import utc_now as utc_now_dt
from metewright.store import utc_now


def status_document(store, config: dict) -> dict:
    observed = store.seat_observations()
    configured_keys = {(seat["provider"], seat.get("account"), seat["seat"]) for seat in config.get("seats", [])}
    keys = sorted(configured_keys | set(observed))
    seats = []
    now = utc_now_dt()
    for provider, account, seat in keys:
        observed_info = observed.get((provider, account, seat), {"observation_count": 0, "latest_observed_at": None})
        observations = store.observations_for_identity(provider, account, seat)
        snapshot = snapshot_document((provider, account, seat), observations, now)
        capacity_observations = [item for item in observations if item["signal"]["type"] in CAPACITY_SIGNAL_TYPES]
        latest_observation = None
        if capacity_observations:
            latest_observation = max(
                capacity_observations, key=lambda item: parse_time(item["observed_at"], "observed_at")
            )
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": snapshot["state"]["value"],
                "reset_at": snapshot["reset_at"]["value"],
                "windows": snapshot["windows"],
                "availability": snapshot["availability"],
                "provenance": snapshot["state"]["provenance"],
                "latest_provenance": latest_observation["provenance"] if latest_observation else None,
                "freshness": freshness_document(snapshot, now),
                "observation_count": observed_info["observation_count"],
                "latest_observed_at": observed_info["latest_observed_at"],
            }
        )
    return {
        "schema_version": "metewright.status.v1",
        "generated_at": utc_now(),
        "fleet": {
            "configured_seat_count": len(configured_keys),
            "observed_seat_count": len(observed),
            "observation_count": store.observation_count(),
            "store": {"db_bytes": store.db_bytes(), "rollup_count": store.rollup_count()},
        },
        "seats": seats,
    }
