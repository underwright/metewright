"""Served-decision journaling for the success-metrics pipeline (gh-159).

Every decision-bearing HTTP response (`/v1/status`, `/v1/availability`,
`/v1/forecast`, `/v1/pick`) appends a small metadata record to the store's
`decision_events` table: which endpoint served the decision, when, and the
worst freshness verdict across the evidence the answer relied on. `metewright
metrics --db` then computes the PRD's "staleness discipline" metric — the
fraction of served decisions backed by fresh data — from real traffic instead
of replay fixtures.

Records carry capacity metadata only (endpoint, verdict, counts, seat
identities) — never request bodies or user content. Recording is fail-safe:
a metrics-path failure must never break a served answer.
"""

import logging
from datetime import datetime

from metewright.derive import format_time

log = logging.getLogger(__name__)

DECISION_ENDPOINTS = frozenset({"/v1/status", "/v1/availability", "/v1/forecast", "/v1/pick", "/v1/preflight"})

_FRESH = "fresh"
_STALE = "stale"
_UNKNOWN = "unknown"


def _seat_freshness_verdict(seats: list[dict], freshness_of) -> str:
    """Worst-case verdict across seats carrying evidence.

    A seat with no evidence answers `unknown` honestly and is excluded from the
    verdict (it neither strengthens nor weakens the fresh-data claim); a fleet
    answer is only as fresh as its weakest evidence-bearing seat.
    """
    verdicts = [verdict for seat in seats if (verdict := freshness_of(seat)) is not None]
    if not verdicts:
        return _UNKNOWN
    if all(verdict == _FRESH for verdict in verdicts):
        return _FRESH
    if any(verdict == _STALE for verdict in verdicts):
        return _STALE
    return _UNKNOWN


def _verdict_from_freshness_block(freshness: dict) -> str | None:
    if not isinstance(freshness, dict):
        return None
    if freshness.get("fresh"):
        return _FRESH
    if freshness.get("evidence_count", 0):
        return _STALE
    return None


def _verdict(path: str, document: dict) -> tuple[str, dict]:
    if path == "/v1/availability":
        freshness = document.get("freshness") or {}
        verdict = _verdict_from_freshness_block(freshness) or _UNKNOWN
        return verdict, {"evidence_count": freshness.get("evidence_count", 0)}
    if path == "/v1/status":
        seats = document.get("seats") or []
        return _seat_freshness_verdict(seats, lambda seat: _verdict_from_freshness_block(seat.get("freshness"))), {
            "seat_count": len(seats)
        }
    if path == "/v1/forecast":
        seats = document.get("seats") or []

        def _forecast_verdict(seat: dict) -> str | None:
            facts = seat.get("facts") or {}
            if facts.get("fresh"):
                return _FRESH
            if facts.get("usage") is not None or facts.get("state") not in (None, "unknown"):
                return _STALE
            return None

        return _seat_freshness_verdict(seats, _forecast_verdict), {"seat_count": len(seats)}
    if path == "/v1/preflight":
        candidates = document.get("candidates") or []
        verdict = _seat_freshness_verdict(candidates, lambda seat: _verdict_from_freshness_block(seat.get("freshness")))
        return verdict, {"candidate_count": len(candidates), "outcome": document.get("outcome")}
    if path == "/v1/pick":
        candidates = document.get("candidates") or []
        verdict = _seat_freshness_verdict(
            candidates, lambda seat: _verdict_from_freshness_block((seat.get("facts") or {}).get("freshness"))
        )
        detail = {"candidate_count": len(candidates), "excluded_count": len(document.get("excluded") or [])}
        lease = document.get("lease") or {}
        if lease.get("allocation_id"):
            detail["leased"] = True
        return verdict, detail
    return _UNKNOWN, {}


def build_decision_event(path: str, document: dict, at: datetime) -> dict:
    verdict, detail = _verdict(path, document)
    return {
        "at": format_time(at),
        "endpoint": path,
        "freshness": verdict,
        "detail": detail,
    }


def record_decision(store, path: str, document: dict, at: datetime) -> None:
    """Journal a served decision; never let the metrics path break a response."""
    try:
        store.record_decision_event(build_decision_event(path, document, at))
    except Exception as exc:  # noqa: BLE001 - journaling must not fail requests
        log.warning("decision event journaling failed for %s: %s", path, exc)
