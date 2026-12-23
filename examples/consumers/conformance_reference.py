#!/usr/bin/env python3
"""Reference adapter for the consumer integration conformance kit (gh-191).

Implements the kit's four-call seam on top of the stdlib neutral client
(``neutral_consumer.AllocationClient``). Run it with::

    python -m metewright.conformance --consumer examples/consumers/conformance_reference.py:ReferenceConsumer

Every decision here is the one the clause list asks for; the adapter imports
nothing from Metewright except the wire contract, so an orchestrator can copy
the policy into its own integration and keep the same kit run green.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from neutral_consumer import AllocationClient, MetewrightError  # noqa: E402

UNSUPPORTED_SCHEMA_MAJOR = "unsupported_schema_major"  # same name as metewright.validation
_ALLOCATION_VERSION = re.compile(r"^metewright\.allocation\.v(\d+)$")


class ConsumerContractError(RuntimeError):
    pass


def classify(document: dict) -> tuple[str, dict | None]:
    """Turn a pick response into a decision. Only fresh, positive evidence routes."""
    for candidate in document.get("candidates") or []:
        facts = candidate.get("facts") or {}
        if facts.get("fresh") is True and facts.get("state") == "available":
            return "route", candidate["identity"]
    for entry in document.get("excluded") or []:
        if (entry.get("evidence") or {}).get("fresh") is True:
            return "unavailable", None  # fresh evidence says no capacity
    return "local", None  # no fresh evidence at all: local policy, no advisory claim


def _pick_arguments(demand: dict) -> tuple[dict, dict | None, dict | None]:
    requirements = demand.get("requirements") or {}
    capability_keys = ("model_tier", "min_context_tokens", "features")
    capability = {key: requirements[key] for key in capability_keys if key in requirements}
    constraints: dict = {}
    nodes = (requirements.get("locality") or {}).get("allowed_nodes")
    if nodes:
        constraints["nodes"] = list(nodes)
    policy = requirements.get("policy") or {}
    if "exclude_unknown" in policy:
        constraints["exclude_unknown"] = policy["exclude_unknown"]
    return capability, requirements.get("effort"), constraints or None


def _result(status: str, **fields) -> dict:
    base = {"status": status, "allocation_id": None, "identity": None, "outcome": None, "release_status": None}
    base.update(fields)
    return base


class ReferenceConsumer:
    def __init__(self, context) -> None:
        self.reporter = context.reporter
        self.client = AllocationClient(context.base_url, reporter=context.reporter, token=context.token)

    def quote(self, demand: dict) -> dict:
        capability, effort, constraints = _pick_arguments(demand)
        try:
            document = self.client.pick(capability, effort, constraints)  # advisory: no lease
        except MetewrightError as exc:
            if exc.status < 500:
                raise
            return {"decision": "local", "identity": None}
        decision, identity = classify(document)
        return {"decision": decision, "identity": identity}

    def run(self, demand: dict, work=None) -> dict:
        capability, effort, constraints = _pick_arguments(demand)
        ttl = (demand.get("reservation") or {}).get("ttl_seconds", 300)
        try:
            document = self.client.pick(capability, effort, constraints, lease_ttl_seconds=ttl, harness=self.reporter)
        except MetewrightError as exc:
            if exc.status < 500:
                raise
            return self._run_local(work)
        lease = document.get("lease") or {}
        if lease.get("status") == "active" and lease.get("allocation_id"):
            return self._run_leased(demand, lease, effort, work)
        decision, _ = classify(document)
        if decision == "local":
            return self._run_local(work)
        return _result("unavailable")  # refused: never run on an unleased seat

    def _run_local(self, work) -> dict:
        if work is not None:
            work(None)  # no Metewright identity: the consumer's local policy picks the seat
        return _result("local")

    def _run_leased(self, demand: dict, lease: dict, effort: dict | None, work) -> dict:
        allocation_id = lease["allocation_id"]
        identity = lease["identity"]
        unit = (effort or {}).get("unit", "requests")
        amount = (effort or {}).get("amount", 0)
        try:
            if work is not None:
                work(identity)  # launch on the identity the lease names
            self.client.report_consumption(allocation_id, unit, amount)
            self.client.report_fit(allocation_id, "success", task_class="conformance")
        finally:
            release = self.release(allocation_id)
        outcome = {
            "schema_version": "metewright.outcome.v1",
            "outcome_id": f"outcome-{allocation_id}",
            "idempotency_key": f"{demand['idempotency_key']}:outcome",
            "consumer": self.reporter,
            "demand_id": demand["demand_id"],
            "allocation_id": allocation_id,
            "terminal_state": "completed",
            "actual_usage": [{"unit": unit, "amount": amount}],
            "join_keys": dict(demand.get("join_keys") or {}),
            "reported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return _result(
            "ran", allocation_id=allocation_id, identity=identity, outcome=outcome, release_status=release.get("status")
        )

    def release(self, allocation_id: str) -> dict:
        return self.client.release(allocation_id)

    def read_back(self, allocation_id: str) -> dict:
        document = self.client.allocation(allocation_id)
        version = str(document.get("schema_version", ""))
        match = _ALLOCATION_VERSION.match(version)
        if not match:
            raise ConsumerContractError(f"malformed schema_version {version!r}")
        if int(match.group(1)) != 1:
            raise ConsumerContractError(
                f"{UNSUPPORTED_SCHEMA_MAJOR}: {version!r} (this adapter speaks metewright.allocation.v1)"
            )
        return document
