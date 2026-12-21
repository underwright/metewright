#!/usr/bin/env python3
"""Reference second-consumer client for Metewright allocation leases (gh-160).

Stdlib only, and deliberately free of any orchestrator-specific surface: it
speaks only the documented neutral `/v1` endpoints (`docs/consumer-integration.md`).
Omnigent — or any other orchestrator — can vendor this file or reimplement the
four calls it makes:

    POST /v1/pick                                   (pre-flight + lease)
    POST /v1/allocations/{allocation_id}/consumption (consumption + outcome)
    POST /v1/allocations/{allocation_id}/release
    GET  /v1/allocations/{allocation_id}

Usage as a library::

    client = AllocationClient("http://127.0.0.1:8780", reporter="omnigent", token=os.environ.get("MW_TOKEN"))
    with client.lease({"model_tier": "heavy"}, {"unit": "requests", "amount": 30}, harness="claude-code") as alloc:
        if alloc.allocation_id is None:
            ...  # no capacity: back off / choose another route
        else:
            run_work_on(alloc.seat)
            alloc.report("requests", 12, outcome="succeeded")
    # release is automatic on exit (idempotent)
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class MetewrightError(RuntimeError):
    def __init__(self, status: int, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class AllocationClient:
    def __init__(self, base_url: str, reporter: str, token: str | None = None, timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.reporter = reporter
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = raw
            raise MetewrightError(exc.code, body) from None

    @staticmethod
    def _allocation_path(allocation_id: str, action: str = "") -> str:
        path = "/v1/allocations/" + urllib.parse.quote(allocation_id, safe="")
        return path + ("/" + action if action else "")

    # -- the four neutral calls -------------------------------------------------
    def pick(self, requirements=None, estimated_cost=None, constraints=None, lease_ttl_seconds=None, harness=None):
        body = {"requirements": requirements or {}}
        if estimated_cost is not None:
            body["estimated_cost"] = estimated_cost
        if constraints is not None:
            body["constraints"] = constraints
        if lease_ttl_seconds is not None:
            body["lease"] = {"ttl_seconds": lease_ttl_seconds, "harness": harness}
        return self._request("POST", "/v1/pick", body)

    def report(self, allocation_id: str, unit: str, amount: float, outcome: str | None = None, detail: str | None = None):
        body = {"unit": unit, "amount": amount, "reporter": self.reporter}
        if outcome is not None:
            body["outcome"] = {"status": outcome, **({"detail": detail} if detail else {})}
        return self._request("POST", self._allocation_path(allocation_id, "consumption"), body)

    def release(self, allocation_id: str):
        return self._request("POST", self._allocation_path(allocation_id, "release"), {})

    def allocation(self, allocation_id: str):
        return self._request("GET", self._allocation_path(allocation_id))

    # -- lifecycle helper -------------------------------------------------------
    def lease(self, requirements=None, estimated_cost=None, harness=None, ttl_seconds=300, constraints=None):
        return _Lease(self, self.pick(requirements, estimated_cost, constraints, ttl_seconds, harness))


class _Lease:
    def __init__(self, client: AllocationClient, pick_document):
        self.client = client
        self.pick_document = pick_document
        lease = pick_document.get("lease") or {}
        self.lease = lease
        self.allocation_id = lease.get("allocation_id")
        self.seat = lease.get("identity")

    def report(self, unit: str, amount: float, outcome: str | None = None, detail: str | None = None):
        return self.client.report(self.allocation_id, unit, amount, outcome, detail)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if self.allocation_id:
            self.client.release(self.allocation_id)
        return False
