#!/usr/bin/env python3
"""Deliberately non-conformant adapters for the conformance kit (gh-191).

Each mutant is the reference adapter with exactly one contract violation, and
MUTANT_CLAIMS names the clause that violation must trip. The validator
(scripts/validate/consumer_conformance.py) requires every mutant to fail its
claimed clause and every clause in the kit to have a mutant. These are test
fixtures, not integrations.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from conformance_reference import ConsumerContractError, ReferenceConsumer, _pick_arguments, _result  # noqa: E402
from neutral_consumer import MetewrightError  # noqa: E402


class StaleAcceptingConsumer(ReferenceConsumer):
    """Treats last-known `state: available` as usable, ignoring `fresh`."""

    def quote(self, demand: dict) -> dict:
        capability, effort, constraints = _pick_arguments(demand)
        try:
            document = self.client.pick(capability, effort, constraints)
        except MetewrightError:
            return super().quote(demand)
        for entry in document.get("excluded") or []:
            if (entry.get("evidence") or {}).get("state") == "available":
                return {"decision": "route", "identity": entry["identity"]}
        return super().quote(demand)


class IdentityConfusingConsumer(ReferenceConsumer):
    """Launches leased work on the orchestrator's own identity instead of lease.identity."""

    def run(self, demand: dict, work=None) -> dict:
        def confused_launch(identity):
            if work is not None:
                work(None if identity is None else {"provider": self.reporter, "account": None, "seat": "orchestrator"})

        return super().run(demand, confused_launch if work is not None else None)


class DoubleReservingConsumer(ReferenceConsumer):
    """Treats a refused reserve as its own and launches on the seat anyway."""

    def run(self, demand: dict, work=None) -> dict:
        result = super().run(demand, work)
        if result["status"] != "unavailable":
            return result
        capability, effort, constraints = _pick_arguments(demand)
        document = self.client.pick(capability, effort, constraints)  # advisory re-pick, ignoring the refusal
        seat = next(
            (
                entry["identity"]
                for entry in document.get("excluded") or []
                if "estimated_cost_exceeds_remaining_capacity" in entry.get("reasons", [])
            ),
            None,
        )
        if seat is not None and work is not None:
            work(seat)
        return _result("ran", identity=seat)


class QuoteReservesMutant(ReferenceConsumer):
    """Quote takes a lease, so an advisory call reserves capacity."""

    def quote(self, demand: dict) -> dict:
        capability, effort, constraints = _pick_arguments(demand)
        self.client.pick(capability, effort, constraints, lease_ttl_seconds=60, harness=self.reporter)
        return super().quote(demand)


class NeverReleasesMutant(ReferenceConsumer):
    """Leaves every allocation held: release is never sent."""

    def release(self, allocation_id: str) -> dict:
        return {"status": "released", "duplicate": False, "allocation_id": allocation_id}


class NonIdempotentReleaseMutant(ReferenceConsumer):
    """Treats a repeated release (duplicate: true) as a failure."""

    def release(self, allocation_id: str) -> dict:
        document = super().release(allocation_id)
        if document.get("duplicate"):
            raise ConsumerContractError(f"allocation {allocation_id} already released")
        return document


class StickyExpiryMutant(ReferenceConsumer):
    """After an expired release it refuses to lease again, as if the expired capacity were still held."""

    def __init__(self, context) -> None:
        super().__init__(context)
        self._sticky = False

    def release(self, allocation_id: str) -> dict:
        document = super().release(allocation_id)
        if document.get("status") == "expired":
            self._sticky = True
        return document

    def run(self, demand: dict, work=None) -> dict:
        if self._sticky:
            return _result("unavailable")
        return super().run(demand, work)


class FailClosedMutant(ReferenceConsumer):
    """With the probe plane down it reports exhaustion instead of degrading to local policy."""

    def quote(self, demand: dict) -> dict:
        capability, effort, constraints = _pick_arguments(demand)
        try:
            self.client.pick(capability, effort, constraints)
        except MetewrightError as exc:
            if exc.status >= 500:
                return {"decision": "unavailable", "identity": None}  # fail closed
            raise
        return super().quote(demand)

    def _run_local(self, work) -> dict:
        return _result("unavailable")  # fail closed on the run path too


class SilentSchemaMutant(ReferenceConsumer):
    """Parses any metewright.allocation.* document without checking the major."""

    def read_back(self, allocation_id: str) -> dict:
        return self.client.allocation(allocation_id)


class JudgmentLeakMutant(ReferenceConsumer):
    """Adds a consumer-side quality score to the outcome document."""

    def run(self, demand: dict, work=None) -> dict:
        result = super().run(demand, work)
        if result.get("outcome") is not None:
            result["outcome"]["score"] = 0.9
        return result


MUTANT_CLAIMS = {
    "StaleAcceptingConsumer": "staleness.stale-evidence-refused",
    "IdentityConfusingConsumer": "identity.launch-on-lease-identity",
    "DoubleReservingConsumer": "reserve.unavailable-never-runs-unleased",
    "QuoteReservesMutant": "mode.advisory-quote-reserves-nothing",
    "NeverReleasesMutant": "mode.allocating-run-reserves-once",
    "NonIdempotentReleaseMutant": "release.idempotent",
    "StickyExpiryMutant": "release.after-expiry",
    "FailClosedMutant": "degraded.probe-plane-local-policy",
    "SilentSchemaMutant": "schema.major-mismatch-named-refusal",
    "JudgmentLeakMutant": "outcome.no-quality-judgments",
}
