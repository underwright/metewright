"""Cross-host observation shipping (gh-66).

Outbox-style: `metewright ship` POSTs journaled observations newer than the
per-sink cursor to a central endpoint in batches. The cursor advances only
after a 2xx response, so a failed ship re-sends the same idempotency keys on
the next run — server-side dedup handles the rest.
"""

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from opentelemetry.trace import Status, StatusCode

from metewright.telemetry import init_telemetry

log = logging.getLogger(__name__)

SHIP_SCHEMA = "metewright.observation-batch.v1"


def _node_identity(store) -> str:
    row = store.connection.execute(
        f"SELECT payload FROM {store._t('observations')} ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    if not row:
        return "unknown"
    try:
        return (json.loads(row["payload"]).get("identity") or {}).get("observer", {}).get("node") or "unknown"
    except (json.JSONDecodeError, AttributeError):
        return "unknown"


def _post_batch(
    endpoint: str, document: dict, timeout: float, token: str | None = None
) -> tuple[bool, str, str | None]:
    """POST one batch. Returns (ok, detail, leader_url_or_None).

    HA underwright planes answer 503 {"error": "not leader", "leader_url": ...}
    on a standby member — surface the leader URL so the caller can follow it.
    """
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
        body = exc.read()[:2000]
        if status == 503:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                payload = {}
            leader = payload.get("leader_url") if payload.get("error") == "not leader" else None
            if isinstance(leader, str) and leader:
                return False, "HTTP 503 not leader", leader
        # 409 = idempotency conflict: the sink already holds these keys.
        if status != 409:
            return False, f"HTTP {status}: {body[:200]!r}", None
        return True, "HTTP 409 (already shipped; deduplicated by sink)", None
    except (urllib.error.URLError, OSError) as exc:
        return False, f"ship request failed: {exc}", None
    if 200 <= status < 300:
        return True, f"HTTP {status}", None
    return False, f"HTTP {status}", None


def _ship_loop(store, endpoint: str, batch_size: int, timeout: float, token: str | None, node: str) -> dict:
    started = time.monotonic()
    with init_telemetry().start_as_current_span("ship.endpoint") as span:
        span.set_attribute("ship.endpoint", endpoint)
        result = _ship_loop_inner(store, endpoint, batch_size, timeout, token, node)
        duration_ms = (time.monotonic() - started) * 1000
        span.set_attributes(
            {"ship.status": result["status"], "ship.shipped": result.get("shipped", 0), "ship.duration_ms": duration_ms}
        )
        if result["status"] != "ok":
            span.set_status(Status(StatusCode.ERROR, result["status"]))
        log.info(
            "ship %s: status=%s shipped=%d in %.0fms",
            endpoint,
            result["status"],
            result.get("shipped", 0),
            duration_ms,
        )
        return result


def _ship_loop_inner(store, endpoint: str, batch_size: int, timeout: float, token: str | None, node: str) -> dict:
    cursor = store.ship_cursor(endpoint)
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
        # Transient sink errors (5xx, transport) get a bounded backoff retry —
        # HA planes intermittently 500 during leader/token-mint churn and a
        # single failure shouldn't fail the whole run. ~15s ceiling per batch
        # keeps a flaky member from eating a whole monitor cycle; persistent
        # failure falls through to the next configured endpoint.
        ok, detail, leader = False, "", None
        for attempt in range(4):
            ok, detail, leader = _post_batch(endpoint, document, timeout, token)
            if ok or leader:
                break
            transient = detail.startswith("HTTP 5") or detail.startswith("ship request failed")
            if not transient or attempt == 3:
                break
            time.sleep(min(2**attempt, 8))
        if not ok:
            if leader:
                return {"status": "redirect", "leader_url": leader, "shipped": shipped}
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


def ship_observations(
    store, endpoints, *, batch_size: int = 200, timeout: float = 15, token: str | None = None
) -> dict:
    """Ship all observations newer than the sink cursor. Returns a summary.

    `endpoints` is a URL or ordered list of HA plane member URLs — each is
    tried in turn so a fully-offline member can't starve the ship leg.
    `leader_url` redirects from standby members are followed (bounded hops);
    each endpoint URL keeps its own cursor and re-ships dedupe at the sink.
    """
    if isinstance(endpoints, str):
        endpoints = [endpoints]
    node = _node_identity(store)
    queue = [e for e in endpoints if e]
    attempts: list[dict] = []
    shipped = 0
    redirects = 0
    while queue and redirects <= 3:
        endpoint = queue.pop(0)
        result = _ship_loop(store, endpoint, batch_size, timeout, token, node)
        shipped = max(shipped, result.get("shipped", 0))
        if result["status"] == "ok":
            result["endpoint"] = endpoint
            if attempts:
                result["failed_members"] = attempts
            return result
        if result.get("status") == "redirect":
            redirects += 1
            leader = result["leader_url"].rstrip("/")
            path = urllib.parse.urlparse(endpoint).path
            queue.insert(0, leader + path)
            log.warning("ship redirected to leader %s", leader + path)
            continue
        attempts.append({"endpoint": endpoint, "detail": result.get("detail")})
        log.warning("ship member %s failed (%s); trying next endpoint", endpoint, result.get("detail"))
    if redirects > 3:
        return {
            "status": "error",
            "node": node,
            "shipped": shipped,
            "detail": "leader redirect chain exceeded",
        }
    return {
        "status": "error",
        "node": node,
        "shipped": shipped,
        "remaining_estimate": store.observation_count(),
        "attempts": attempts,
        "detail": "all ship endpoints failed",
    }
