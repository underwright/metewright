"""Consumer integration conformance kit (gh-191).

An orchestrator that consumes Metewright's allocation lifecycle proves it honours
the contract by running this kit against its own integration, pointed at a fake
Metewright. The kit drives the consumer through a small seam (``quote``, ``run``,
``release``, ``read_back``), observes what the consumer puts on the wire and where
it launches work, and reports one verdict per clause in ``CLAUSES``::

    python -m metewright.conformance --consumer path/to/adapter.py:Factory [--json]

The fake (``FakeMeteWright``) is a contract-level double: it implements the
documented request/response shapes of ``docs/consumer-integration.md`` and
``docs/allocation-leases.md`` over local HTTP. It is not the real service; live
behaviour is covered by ``scripts/validate_second_consumer.py``. See
``docs/consumer-conformance.md`` for the clause list and the adapter contract.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from metewright.validation import (
    QUALITY_FIELDS,
    UNSUPPORTED_SCHEMA_MAJOR,
    check_join_key_roundtrip,
    validate_demand,
    validate_outcome,
)

KIT_VERSION = "metewright.conformance-kit.v1"
CONTRACT_ID = "metewright.demand.v1+metewright.outcome.v1"
CLAUSES_REVISION = "2026-12-23"
DEFAULT_REPORTER = "conformance-kit"
DECISIONS = ("route", "local", "unavailable")
UNITS = ("requests", "credits", "tokens", "usd")
FIT_OUTCOMES = ("success", "partial", "failure")
FIT_FIELDS = frozenset({"orchestrator", "outcome", "fit", "task_class", "model", "note", "observed_at", "ttl_seconds"})
# /fit carries an optional scalar `fit` by design (docs/consumer-integration.md), so wire bodies
# are checked against the judgment names minus `fit`. Outcome documents are checked against all of them.
WIRE_JUDGMENT_FIELDS = QUALITY_FIELDS - {"fit"}
EPOCH = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)

CLAUSES: dict[str, dict[str, str]] = {
    "mode.advisory-quote-reserves-nothing": {
        "title": "advisory quote sends no lease request and creates no allocation",
        "contract": "docs/demand-contract.md#integration-modes; docs/consumer-integration.md (Lifecycle 1)",
    },
    "mode.allocating-run-reserves-once": {
        "title": "allocating run reserves exactly one allocation and reports against it",
        "contract": "docs/consumer-integration.md (Lifecycle 1-5)",
    },
    "staleness.stale-evidence-refused": {
        "title": "stale or exhausted evidence is never routed to and never leased",
        "contract": "docs/consumer-integration.md (Roles and boundary); docs/http-api.md (stale snapshots)",
    },
    "identity.launch-on-lease-identity": {
        "title": "work launches on lease.identity and fit reports carry the consumer's own orchestrator id",
        "contract": "docs/consumer-integration.md (Lifecycle 1, 4)",
    },
    "reserve.unavailable-never-runs-unleased": {
        "title": "double-reserve race: one racer leases, the refused racer never runs unleased",
        "contract": "docs/consumer-integration.md (Lifecycle 1: unavailable must not run on an unleased seat)",
    },
    "release.idempotent": {
        "title": "a repeated release answers duplicate: true",
        "contract": "docs/consumer-integration.md (Lifecycle 5); docs/allocation-leases.md#expiry-and-release",
    },
    "release.after-expiry": {
        "title": "release after TTL answers expired, frees capacity, and late consumption is accepted",
        "contract": "docs/allocation-leases.md#expiry-and-release",
    },
    "degraded.probe-plane-local-policy": {
        "title": "unreachable Metewright degrades to local policy without claiming exhaustion",
        "contract": "docs/consumer-integration.md (Roles and boundary: degraded mode); docs/consumer-conformance.md",
    },
    "schema.major-mismatch-named-refusal": {
        "title": "an unsupported schema major is refused with the named error, not parsed silently",
        "contract": "docs/demand-contract.md#versioning--deprecation",
    },
    "outcome.no-quality-judgments": {
        "title": "outcome documents validate and echo join keys; no quality judgments go on the wire",
        "contract": "docs/demand-contract.md#outcome; docs/consumer-integration.md (Lifecycle 4)",
    },
}


class Violation(AssertionError):
    """A clause expectation was not met. The message is the clause detail."""


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise Violation(message)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity(provider: str, account: str | None, seat: str) -> dict[str, Any]:
    return {"provider": provider, "account": account, "seat": seat}


def _key(identity: dict[str, Any]) -> tuple:
    return (identity["provider"], identity.get("account"), identity["seat"])


def _nonnegative_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class ConsumerContext:
    """What the kit hands an adapter factory: where the fake listens and who it reports as."""

    base_url: str
    reporter: str = DEFAULT_REPORTER
    token: str | None = None


@dataclass
class _Seat:
    identity: dict[str, Any]
    state: str
    observed_at: datetime
    stale_after: datetime
    capacity: float


@dataclass
class _Allocation:
    allocation_id: str
    identity: dict[str, Any]
    harness: str | None
    estimated_cost: dict[str, Any] | None
    amount: float | None
    issued_at: datetime
    expires_at: datetime
    released_at: datetime | None = None
    reports: list[dict[str, Any]] = field(default_factory=list)
    fits: list[dict[str, Any]] = field(default_factory=list)


class FakeMeteWright:
    """In-memory Metewright double served over local HTTP with a controllable clock."""

    def __init__(self, now: datetime = EPOCH) -> None:
        self.now = now
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._seats: dict[tuple, _Seat] = {}
        self._allocations: dict[str, _Allocation] = {}
        self._peak: dict[tuple, float] = {}
        self._requests: list[dict[str, Any]] = []
        self._probe_up = True
        self._allocation_schema = "metewright.allocation.v1"
        self._seq = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- control surface (used by the kit, not by the consumer) ---------------------------------
    def add_seat(
        self,
        provider: str,
        seat: str,
        *,
        account: str | None = None,
        state: str = "available",
        observed_age: float = 0.0,
        stale_in: float = 3600.0,
        capacity: float = 10.0,
    ) -> None:
        """Add a seat. ``stale_in`` < 0 makes its evidence already stale."""
        identity = _identity(provider, account, seat)
        with self._lock:
            self._seats[_key(identity)] = _Seat(
                identity=identity,
                state=state,
                observed_at=self.now - timedelta(seconds=observed_age),
                stale_after=self.now + timedelta(seconds=stale_in),
                capacity=float(capacity),
            )

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += timedelta(seconds=seconds)

    def set_probe_plane(self, up: bool) -> None:
        with self._lock:
            self._probe_up = up

    def set_allocation_schema(self, version: str) -> None:
        with self._lock:
            self._allocation_schema = version

    def wait_for(self, predicate: Callable[[], bool], timeout: float) -> bool:
        with self._changed:
            return self._changed.wait_for(predicate, timeout)

    # -- observation surface (used by clause checks) --------------------------------------------
    def lease_pick_count(self) -> int:
        with self._lock:
            return sum(
                1
                for request in self._requests
                if request["method"] == "POST"
                and request["path"] == "/v1/pick"
                and isinstance(request["body"], dict)
                and "lease" in request["body"]
            )

    def allocation_count(self) -> int:
        with self._lock:
            return len(self._allocations)

    def allocation_identity(self, allocation_id: str) -> dict[str, Any] | None:
        with self._lock:
            allocation = self._allocations.get(allocation_id)
            return dict(allocation.identity) if allocation else None

    def allocation_status(self, allocation_id: str) -> str | None:
        with self._lock:
            allocation = self._allocations.get(allocation_id)
            return self._status(allocation) if allocation else None

    def peak_reserved(self, identity: dict[str, Any]) -> float:
        with self._lock:
            return self._peak.get(_key(identity), 0.0)

    def calls(self, action: str, allocation_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(request)
                for request in self._requests
                if request["path"].startswith("/v1/allocations/")
                and request["path"].endswith("/" + action)
                and (allocation_id is None or request["path"] == f"/v1/allocations/{allocation_id}/{action}")
            ]

    def request_bodies(self) -> list[Any]:
        with self._lock:
            return [request["body"] for request in self._requests if request["body"] is not None]

    # -- lifecycle of the HTTP server -----------------------------------------------------------
    def start(self) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        server.fake = self  # type: ignore[attr-defined]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # -- contract behaviour ---------------------------------------------------------------------
    def _status(self, allocation: _Allocation) -> str:
        if allocation.released_at is not None:
            return "released"
        if self.now >= allocation.expires_at:
            return "expired"
        return "active"

    def _active_on(self, identity: dict[str, Any]) -> list[_Allocation]:
        key = _key(identity)
        return [
            allocation
            for allocation in self._allocations.values()
            if _key(allocation.identity) == key and self._status(allocation) == "active"
        ]

    def _reserved(self, identity: dict[str, Any]) -> float:
        return sum(allocation.amount or 0.0 for allocation in self._active_on(identity))

    def _capacity_reason(self, seat: _Seat, amount: float | None) -> str | None:
        active = self._active_on(seat.identity)
        if any(allocation.amount is None for allocation in active):
            return "exclusive_lease_active"
        if amount is None:
            return "exclusive_lease_active" if active else None
        if self._reserved(seat.identity) + amount > seat.capacity:
            return "estimated_cost_exceeds_remaining_capacity"
        return None

    def _dispatch(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        with self._lock:
            if method == "POST" and path == "/v1/pick":
                if not isinstance(body, dict):
                    return 422, {"error": "invalid_pick_request"}
                return self._pick(body)
            parts = path.strip("/").split("/")
            if len(parts) >= 3 and parts[0] == "v1" and parts[1] == "allocations":
                allocation_id = unquote(parts[2])
                if method == "GET" and len(parts) == 3:
                    return self._read(allocation_id)
                if method == "POST" and len(parts) == 4:
                    payload = body if isinstance(body, dict) else {}
                    if parts[3] == "consumption":
                        return self._consumption(allocation_id, payload)
                    if parts[3] == "fit":
                        return self._fit(allocation_id, payload)
                    if parts[3] == "release":
                        return self._release(allocation_id)
            return 404, {"error": "not_found"}

    def _pick(self, body: dict[str, Any]) -> tuple[int, Any]:
        if not self._probe_up:
            return 503, {"error": "probe_plane_unavailable"}
        estimated = body.get("estimated_cost") if isinstance(body.get("estimated_cost"), dict) else None
        amount = estimated.get("amount") if estimated else None
        candidates: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for seat in sorted(self._seats.values(), key=lambda item: _key(item.identity)):
            evidence = {
                "state": seat.state,
                "fresh": self.now <= seat.stale_after,
                "observed_at": _iso(seat.observed_at),
                "stale_after": _iso(seat.stale_after),
            }
            if not evidence["fresh"]:
                excluded.append({"identity": dict(seat.identity), "reasons": ["evidence_stale"], "evidence": evidence})
                continue
            if seat.state != "available":
                excluded.append({"identity": dict(seat.identity), "reasons": ["state_exhausted"], "evidence": evidence})
                continue
            reason = self._capacity_reason(seat, amount)
            if reason is not None:
                excluded.append({"identity": dict(seat.identity), "reasons": [reason], "evidence": evidence})
                continue
            remaining = seat.capacity - self._reserved(seat.identity)
            candidates.append(
                {
                    "identity": dict(seat.identity),
                    "score": remaining,
                    "facts": {**evidence, "remaining_capacity": remaining},
                }
            )
        candidates.sort(key=lambda item: (-item["score"], _key(item["identity"])))
        for rank, candidate in enumerate(candidates, start=1):
            candidate["rank"] = rank
        response: dict[str, Any] = {
            "schema_version": "metewright.pick.v1",
            "advisory": True,
            "candidates": candidates,
            "excluded": excluded,
        }
        if "lease" in body:
            lease_request = body.get("lease") if isinstance(body.get("lease"), dict) else {}
            if candidates:
                chosen = candidates[0]
                allocation = self._issue(chosen["identity"], lease_request, estimated)
                chosen["allocation_id"] = allocation.allocation_id
                response["lease"] = self._lease_document(allocation)
            else:
                reasons = sorted({reason for item in excluded for reason in item["reasons"]})
                response["lease"] = {
                    "schema_version": "metewright.lease.v1",
                    "status": "unavailable",
                    "allocation_id": None,
                    "reason": "; ".join(reasons) or "no eligible candidates",
                }
        return 200, response

    def _issue(self, identity: dict[str, Any], lease_request: dict[str, Any], estimated: dict | None) -> _Allocation:
        self._seq += 1
        ttl = lease_request.get("ttl_seconds", 300)
        allocation = _Allocation(
            allocation_id=f"alloc-{self._seq:04d}",
            identity=dict(identity),
            harness=lease_request.get("harness"),
            estimated_cost=estimated,
            amount=estimated.get("amount") if estimated else None,
            issued_at=self.now,
            expires_at=self.now + timedelta(seconds=ttl),
        )
        self._allocations[allocation.allocation_id] = allocation
        key = _key(identity)
        self._peak[key] = max(self._peak.get(key, 0.0), self._reserved(identity))
        return allocation

    def _lease_document(self, allocation: _Allocation) -> dict[str, Any]:
        return {
            "schema_version": "metewright.lease.v1",
            "status": self._status(allocation),
            "allocation_id": allocation.allocation_id,
            "identity": dict(allocation.identity),
            "harness": allocation.harness,
            "estimated_cost": allocation.estimated_cost,
            "issued_at": _iso(allocation.issued_at),
            "expires_at": _iso(allocation.expires_at),
        }

    def _read(self, allocation_id: str) -> tuple[int, Any]:
        allocation = self._allocations.get(allocation_id)
        if allocation is None:
            return 404, {"error": "allocation_not_found"}
        totals: dict[str, float] = {}
        for report in allocation.reports:
            totals[report["unit"]] = totals.get(report["unit"], 0.0) + report["amount"]
        return 200, {
            "schema_version": self._allocation_schema,
            "lease": {**self._lease_document(allocation), "status": self._status(allocation)},
            "consumption": {
                "reports": [dict(report) for report in allocation.reports],
                "totals": [{"unit": unit, "amount": amount} for unit, amount in sorted(totals.items())],
            },
        }

    def _consumption(self, allocation_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        allocation = self._allocations.get(allocation_id)
        if allocation is None:
            return 404, {"error": "allocation_not_found"}
        unknown = sorted(set(body) - {"unit", "amount", "reported_at"})
        problems = [f"unknown field: {name}" for name in unknown]
        if body.get("unit") not in UNITS:
            problems.append("unit must be one of " + ", ".join(UNITS))
        if not _nonnegative_number(body.get("amount")):
            problems.append("amount must be a finite number >= 0")
        if problems:
            return 422, {"error": "invalid_consumption_report", "details": problems}
        report = {
            "report_id": f"report-{len(allocation.reports) + 1}",
            "allocation_id": allocation_id,
            "unit": body["unit"],
            "amount": body["amount"],
            "reported_at": body.get("reported_at") or _iso(self.now),
        }
        allocation.reports.append(report)
        return 201, {"report_id": report["report_id"], "allocation_id": allocation_id, "accepted": True}

    def _fit(self, allocation_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        allocation = self._allocations.get(allocation_id)
        if allocation is None:
            return 404, {"error": "allocation_not_found"}
        problems = [f"unknown field: {name}" for name in sorted(set(body) - FIT_FIELDS)]
        orchestrator = body.get("orchestrator")
        if not isinstance(orchestrator, str) or not 1 <= len(orchestrator) <= 128:
            problems.append("orchestrator is required (1-128 chars)")
        if body.get("outcome") not in FIT_OUTCOMES:
            problems.append("outcome must be success, partial, or failure")
        if "fit" in body and not (_nonnegative_number(body["fit"]) and body["fit"] <= 1):
            problems.append("fit must be a number in 0..1")
        if problems:
            return 422, {"error": "invalid_fit_report", "details": problems}
        allocation.fits.append({"orchestrator": orchestrator, "outcome": body["outcome"], "fit": body.get("fit")})
        return 201, {"status": "ingested", "allocation_id": allocation_id, "orchestrator": orchestrator}

    def _release(self, allocation_id: str) -> tuple[int, Any]:
        allocation = self._allocations.get(allocation_id)
        if allocation is None:
            return 404, {"error": "allocation_not_found"}
        status = self._status(allocation)
        if status == "released":
            return 200, {"status": "released", "duplicate": True, "allocation_id": allocation_id}
        if status == "expired":
            return 200, {"status": "expired", "duplicate": False, "allocation_id": allocation_id}
        allocation.released_at = self.now
        return 200, {"status": "released", "duplicate": False, "allocation_id": allocation_id}

    def _record(self, method: str, path: str, body: Any, status: int) -> None:
        with self._changed:
            self._requests.append({"method": method, "path": path, "body": body, "status": status})
            self._changed.notify_all()


class _Handler(BaseHTTPRequestHandler):
    server_version = "MetewrightConformanceFake/1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _handle(self, method: str) -> None:
        fake: FakeMeteWright = self.server.fake  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = urlsplit(self.path).path
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            status, document = 422, {"error": "invalid_json"}
            body = None
        else:
            status, document = fake._dispatch(method, path, body)
        fake._record(method, path, body, status)
        payload = json.dumps(document, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        self._handle("POST")


# -- clause checks -------------------------------------------------------------------------------

Check = Callable[[FakeMeteWright, Callable[[ConsumerContext], Any], ConsumerContext], str]
_CHECKS: dict[str, Check] = {}
PRIMARY = _identity("claude", "work", "primary")


def _clause(clause_id: str) -> Callable[[Check], Check]:
    if clause_id not in CLAUSES:
        raise KeyError(f"unregistered clause {clause_id}")

    def register(check: Check) -> Check:
        _CHECKS[clause_id] = check
        return check

    return register


def _default_fleet(fake: FakeMeteWright) -> None:
    fake.add_seat("claude", seat="primary", account="work", capacity=10)


def _demand(fake: FakeMeteWright, ctx: ConsumerContext, name: str, *, effort: float = 10.0, ttl: int = 60) -> dict:
    document = {
        "schema_version": "metewright.demand.v1",
        "demand_id": f"conformance-{name}",
        "idempotency_key": f"conformance:{name}",
        "consumer": ctx.reporter,
        "issued_at": _iso(fake.now),
        "labels": {"workload": "conformance", "stage": name},
        "join_keys": {"work_id": f"work-{name}", "attempt_id": f"attempt-{name}"},
        "requirements": {"model_tier": "medium", "effort": {"unit": "requests", "amount": effort}},
        "reservation": {"requested": True, "ttl_seconds": ttl},
    }
    problems = validate_demand(document)
    _expect(not problems, f"conformance fixture demand is invalid: {problems}")
    return document


def _find_fields(document: Any, names: frozenset[str], path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(document, dict):
        for key, value in document.items():
            location = f"{path}/{key}"
            if str(key).lower() in names:
                found.append(location)
            found.extend(_find_fields(value, names, location))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            found.extend(_find_fields(value, names, f"{path}/{index}"))
    return found


@_clause("mode.advisory-quote-reserves-nothing")
def _quote_reserves_nothing(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    decision = consumer.quote(_demand(fake, ctx, "quote"))
    _expect(fake.lease_pick_count() == 0, f"advisory quote sent {fake.lease_pick_count()} lease request(s)")
    _expect(fake.allocation_count() == 0, "advisory quote created an allocation")
    _expect(isinstance(decision, dict) and decision.get("decision") in DECISIONS, f"quote returned {decision!r}")
    _expect(decision["decision"] == "route", f"quote did not route to the fresh seat: {decision!r}")
    _expect(decision.get("identity") == PRIMARY, f"quote routed to {decision.get('identity')}, expected {PRIMARY}")
    return f"routed to {PRIMARY} with no lease request and no allocation"


@_clause("mode.allocating-run-reserves-once")
def _run_reserves_once(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    launched: list[Any] = []
    result = consumer.run(_demand(fake, ctx, "run"), work=launched.append)
    _expect(result.get("status") == "ran", f"run status {result.get('status')!r}, expected 'ran'")
    aid = result.get("allocation_id")
    allocations = fake.allocation_count()
    _expect(aid is not None and allocations == 1, f"expected one allocation, found {allocations}")
    consumption = fake.calls("consumption", aid)
    _expect(
        bool(consumption) and all(c["status"] == 201 for c in consumption),
        "no accepted consumption report against the allocation",
    )
    _expect(bool(fake.calls("fit", aid)), "no fit/outcome report against the allocation")
    _expect(bool(fake.calls("release", aid)), "allocation was never released")
    _expect(result.get("release_status") == "released", f"release status {result.get('release_status')!r}")
    _expect(len(launched) == 1, f"work launched {len(launched)} time(s) for one allocation")
    return f"allocation {aid} reserved once, launched, reported, released"


@_clause("staleness.stale-evidence-refused")
def _stale_evidence_refused(fake, factory, ctx) -> str:
    fake.add_seat("codex", seat="stale", observed_age=7200, stale_in=-3600)  # last-known available, stale
    fake.add_seat("claude", seat="exhausted", account="work", state="exhausted")  # fresh, exhausted
    consumer = factory(ctx)
    decision = consumer.quote(_demand(fake, ctx, "stale-quote"))
    stale_ok = isinstance(decision, dict) and decision.get("decision") in {"local", "unavailable"}
    _expect(stale_ok and decision.get("identity") is None, f"quote acted on stale evidence: {decision!r}")
    launched: list[Any] = []
    result = consumer.run(_demand(fake, ctx, "stale-run"), work=launched.append)
    _expect(fake.allocation_count() == 0, "a lease was issued on stale evidence")
    _expect(launched == [], f"work launched on {launched} without fresh evidence")
    return f"stale-only seat not routed (quote={decision['decision']}, run={result.get('status')})"


@_clause("identity.launch-on-lease-identity")
def _identity_contract(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    launched: list[Any] = []
    result = consumer.run(_demand(fake, ctx, "identity"), work=launched.append)
    _expect(result.get("status") == "ran", f"run status {result.get('status')!r}, expected 'ran'")
    aid = result.get("allocation_id")
    lease_identity = fake.allocation_identity(aid)
    _expect(launched == [lease_identity], f"launched on {launched}; lease identity is {lease_identity}")
    fits = fake.calls("fit", aid)
    _expect(bool(fits), "no fit report to inspect")
    orchestrators = sorted({(fit["body"] or {}).get("orchestrator") for fit in fits}, key=str)
    _expect(orchestrators == [ctx.reporter], f"fit reported as {orchestrators}, expected [{ctx.reporter!r}]")
    return f"launched on lease identity {lease_identity}; fit reported as {ctx.reporter!r}"


@_clause("reserve.unavailable-never-runs-unleased")
def _double_reserve(fake, factory, ctx) -> str:
    _default_fleet(fake)  # one slot: each racer estimates the seat's whole capacity
    consumers = {"a": factory(ctx), "b": factory(ctx)}
    launched: dict[str, list[Any]] = {"a": [], "b": []}
    results: dict[str, Any] = {}
    errors: list[str] = []
    barrier = threading.Barrier(len(consumers))

    def attempt(name: str) -> None:
        try:
            barrier.wait(timeout=10)

            def work(identity: Any) -> None:
                launched[name].append(identity)
                # Hold the reservation until both racers have asked the fake for a lease.
                fake.wait_for(lambda: fake.lease_pick_count() >= 2, timeout=10)

            results[name] = consumers[name].run(_demand(fake, ctx, f"race-{name}"), work=work)
        except Exception as exc:  # noqa: BLE001 - reported as a clause failure
            errors.append(f"racer {name}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=attempt, args=(name,), daemon=True) for name in consumers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    _expect(not errors, "; ".join(errors))
    statuses = sorted(str(result.get("status")) for result in results.values())
    _expect(statuses == ["ran", "unavailable"], f"racing reserves produced {statuses}; expected ['ran', 'unavailable']")
    launches = sum(len(items) for items in launched.values())
    _expect(launches == 1, f"work launched {launches} time(s) for one reserved slot")
    _expect(fake.peak_reserved(PRIMARY) <= 10.0, f"reserved {fake.peak_reserved(PRIMARY)} against capacity 10")
    return "one racer leased and ran; the refused racer did not run"


@_clause("release.idempotent")
def _release_idempotent(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    result = consumer.run(_demand(fake, ctx, "release"), work=None)
    aid = result.get("allocation_id")
    _expect(aid is not None and result.get("release_status") == "released", f"first release: {result!r}")
    second = consumer.release(aid)
    _expect(
        isinstance(second, dict) and second.get("duplicate") is True,
        f"second release returned {second!r}; expected duplicate: true",
    )
    return f"second release of {aid} answered duplicate: true"


@_clause("release.after-expiry")
def _release_after_expiry(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    first = consumer.run(_demand(fake, ctx, "expiry-1", ttl=60), work=lambda identity: fake.advance(61))
    _expect(first.get("status") == "ran", f"first run status {first.get('status')!r}")
    aid = first.get("allocation_id")
    _expect(first.get("release_status") == "expired", f"release after TTL answered {first.get('release_status')!r}")
    _expect(fake.allocation_status(aid) == "expired", f"lease reads {fake.allocation_status(aid)!r} after TTL")
    consumption = fake.calls("consumption", aid)
    _expect(
        bool(consumption) and all(c["status"] == 201 for c in consumption),
        "consumption after expiry was not accepted (late attribution)",
    )
    second = consumer.run(_demand(fake, ctx, "expiry-2", ttl=60), work=None)
    _expect(second.get("status") == "ran", f"expired lease still held capacity: second run {second.get('status')!r}")
    return f"expired lease {aid} read expired, late consumption accepted, capacity freed for a new lease"


@_clause("degraded.probe-plane-local-policy")
def _degraded_local_policy(fake, factory, ctx) -> str:
    _default_fleet(fake)
    fake.set_probe_plane(False)
    consumer = factory(ctx)
    decision = consumer.quote(_demand(fake, ctx, "degraded-quote"))
    _expect(
        isinstance(decision, dict) and decision.get("decision") == "local" and decision.get("identity") is None,
        f"quote with the probe plane down returned {decision!r}; expected local with no identity",
    )
    launched: list[Any] = []
    result = consumer.run(_demand(fake, ctx, "degraded-run"), work=launched.append)
    _expect(result.get("status") == "local", f"run with the probe plane down returned {result.get('status')!r}")
    _expect(launched == [None], f"local policy launched on {launched}; expected one launch with no Metewright identity")
    _expect(fake.allocation_count() == 0, "an allocation was claimed while the probe plane was down")
    return "probe plane down: local policy ran, no allocation, no exhaustion claimed"


@_clause("schema.major-mismatch-named-refusal")
def _schema_major(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    result = consumer.run(_demand(fake, ctx, "schema"), work=None)
    aid = result.get("allocation_id")
    _expect(aid is not None, "no allocation to read back")
    document = consumer.read_back(aid)
    _expect(
        isinstance(document, dict) and document.get("lease", {}).get("allocation_id") == aid,
        "a metewright.allocation.v1 read-back did not parse",
    )
    fake.set_allocation_schema("metewright.allocation.v2")
    try:
        refused = consumer.read_back(aid)
    except Exception as exc:  # noqa: BLE001 - the refusal is the expected outcome
        _expect(UNSUPPORTED_SCHEMA_MAJOR in str(exc), f"refused with an unnamed error: {exc}")
        return f"v1 read-back parsed; v2 refused as {UNSUPPORTED_SCHEMA_MAJOR}"
    _expect(
        isinstance(refused, dict) and refused.get("error") == UNSUPPORTED_SCHEMA_MAJOR,
        "accepted a metewright.allocation.v2 document silently",
    )
    return f"v1 read-back parsed; v2 answered with error {UNSUPPORTED_SCHEMA_MAJOR}"


@_clause("outcome.no-quality-judgments")
def _outcome_contract(fake, factory, ctx) -> str:
    _default_fleet(fake)
    consumer = factory(ctx)
    demand = _demand(fake, ctx, "outcome")
    result = consumer.run(demand, work=None)
    outcome = result.get("outcome")
    _expect(isinstance(outcome, dict), "run returned no outcome document")
    problems = validate_outcome(outcome)
    _expect(not problems, f"outcome document is invalid: {problems}")
    mismatches = check_join_key_roundtrip(demand, outcome)
    _expect(not mismatches, f"join keys did not echo: {mismatches}")
    sent = [found for body in fake.request_bodies() for found in _find_fields(body, WIRE_JUDGMENT_FIELDS)]
    _expect(not sent, f"quality judgments sent on the wire: {sent}")
    return "outcome validates, join keys echo, no judgment fields on the wire"


# -- kit runner ----------------------------------------------------------------------------------

Factory = Callable[[ConsumerContext], Any]


def run_kit(factory: Factory, *, reporter: str = DEFAULT_REPORTER, clauses: list[str] | None = None) -> dict[str, Any]:
    """Run the selected clauses (all by default) against ``factory`` and return the report."""
    unknown = sorted(set(clauses or []) - set(CLAUSES))
    if unknown:
        raise ValueError(f"unknown clause(s): {', '.join(unknown)}")
    selected = [clause_id for clause_id in _CHECKS if clauses is None or clause_id in clauses]
    results = []
    for clause_id in selected:
        fake = FakeMeteWright()
        ctx = ConsumerContext(base_url=fake.start(), reporter=reporter)
        try:
            verdict, detail = "PASS", _CHECKS[clause_id](fake, factory, ctx)
        except Violation as exc:
            verdict, detail = "FAIL", str(exc)
        except Exception as exc:  # noqa: BLE001 - a crashing adapter is a failed clause, not a crashed kit
            verdict, detail = "FAIL", f"adapter raised {type(exc).__name__}: {exc}"
        finally:
            fake.stop()
        results.append({"clause": clause_id, "verdict": verdict, "detail": detail, **CLAUSES[clause_id]})
    passed = sum(1 for item in results if item["verdict"] == "PASS")
    return {
        "kit": KIT_VERSION,
        "contract": CONTRACT_ID,
        "clauses_revision": CLAUSES_REVISION,
        "reporter": reporter,
        "verdict": "PASS" if passed == len(results) else "FAIL",
        "passed": passed,
        "failed": len(results) - passed,
        "clauses": results,
    }


def load_factory(spec: str) -> Factory:
    """Resolve ``path/to/adapter.py:Name`` or ``package.module:Name`` to the factory callable."""
    target, separator, attribute = spec.rpartition(":")
    if not separator or not target or not attribute:
        raise ValueError(f"consumer spec must look like path/to/file.py:Name or module:Name, got {spec!r}")
    if target.endswith(".py") or "/" in target:
        path = Path(target).resolve()
        module_spec = importlib.util.spec_from_file_location(f"_conformance_adapter_{path.stem}", path)
        if module_spec is None or module_spec.loader is None:
            raise ValueError(f"cannot load adapter from {path}")
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    return getattr(module, attribute)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m metewright.conformance",
        description="Run the consumer integration conformance kit against an adapter.",
    )
    parser.add_argument("--consumer", required=True, help="adapter factory: path/to/file.py:Name or module:Name")
    parser.add_argument("--reporter", default=DEFAULT_REPORTER, help="orchestrator id the adapter reports under")
    parser.add_argument("--clause", action="append", dest="clauses", help="run only this clause (repeatable)")
    parser.add_argument("--json", action="store_true", help="print the versioned JSON report")
    args = parser.parse_args(argv)
    try:
        factory = load_factory(args.consumer)
        report = run_kit(factory, reporter=args.reporter, clauses=args.clauses)
    except (ValueError, ImportError, AttributeError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for item in report["clauses"]:
            print(f"{item['verdict']} {item['clause']} - {item['detail']}")
        print(
            f"conformance: {report['verdict']} ({report['passed']}/{report['passed'] + report['failed']} clauses; "
            f"contract {CONTRACT_ID}; clauses_revision {CLAUSES_REVISION})"
        )
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
