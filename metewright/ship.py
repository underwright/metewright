"""Cross-host observation shipping (gh-66).

Outbox-style: `metewright ship` POSTs journaled observations newer than the
per-sink cursor to a central endpoint in batches. The cursor advances only
after a 2xx response, so a failed ship re-sends the same idempotency keys on
the next run — server-side dedup handles the rest.
"""

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger(__name__)

SHIP_SCHEMA = "metewright.observation-batch.v1"


def _node_identity(store) -> str:
    row = store.connection.execute("SELECT payload FROM observations ORDER BY sequence DESC LIMIT 1").fetchone()
    if not row:
        return "unknown"
    try:
        return (json.loads(row["payload"]).get("identity") or {}).get("observer", {}).get("node") or "unknown"
    except (json.JSONDecodeError, AttributeError):
        return "unknown"


def _post_batch(endpoint: str, document: dict, timeout: float, token: str | None = None) -> tuple[bool, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(document).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        # 409 = idempotency conflict: the sink already holds these keys.
        if status != 409:
            return False, f"HTTP {status}: {exc.read()[:200]!r}"
        return True, "HTTP 409 (already shipped; deduplicated by sink)"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"ship request failed: {exc}"
    if 200 <= status < 300:
        return True, f"HTTP {status}"
    return False, f"HTTP {status}"


def ship_observations(
    store, endpoint: str, *, batch_size: int = 200, timeout: float = 15, token: str | None = None
) -> dict:
    """Ship all observations newer than the sink cursor. Returns a summary."""
    cursor = store.ship_cursor(endpoint)
    node = _node_identity(store)
    shipped = 0
    last_sequence = cursor
    detail = "nothing to ship"

    while True:
        batch = store.unshipped_observations(last_sequence, batch_size)
        if not batch:
            break
        document = {
            "schema_version": SHIP_SCHEMA,
            "node": node,
            "shipped_at": datetime.now(timezone.utc).isoformat(),
            "observations": [row["payload"] for row in batch],
        }
        ok, detail = _post_batch(endpoint, document, timeout, token)
        if not ok:
            log.warning("ship to %s failed after %d observations: %s", endpoint, shipped, detail)
            return {
                "status": "error",
                "endpoint": endpoint,
                "node": node,
                "shipped": shipped,
                "remaining_estimate": store.observation_count() - last_sequence,
                "detail": detail,
            }
        last_sequence = batch[-1]["sequence"]
        store.advance_ship_cursor(endpoint, last_sequence)
        shipped += len(batch)
        if len(batch) < batch_size:
            break

    return {
        "status": "ok",
        "endpoint": endpoint,
        "node": node,
        "shipped": shipped,
        "cursor": last_sequence,
        "detail": detail,
    }
