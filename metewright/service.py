from metewright.store import utc_now


def status_document(store, config: dict) -> dict:
    observed = store.seat_observations()
    configured_keys = {(seat["provider"], seat.get("account"), seat["seat"]) for seat in config.get("seats", [])}
    keys = sorted(configured_keys | set(observed))
    seats = []
    for provider, account, seat in keys:
        observed_info = observed.get((provider, account, seat), {"observation_count": 0, "latest_observed_at": None})
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": "unknown",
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
        },
        "seats": seats,
    }
