#!/usr/bin/env python3
"""Validate the concurrency capacity class (gh-156, vision #13 class 4).

Self-contained: builds an in-memory SQLite store, seeds fixture
observations and seat config, and exercises the same document builders that
serve `POST /v1/pick`, `GET /v1/status`, and `GET /v1/availability`. No
network, no credentials, no shared state; nothing to tear down.

Requirements: the repo's Python deps (`pip install -r requirements-dev.txt`).
Run: python scripts/validate_concurrency_class.py   (exit 0 = all PASS)

Cases:
  AC1  positive: concurrency active<limit leaves quota `available` seat available
       negative: concurrency active>=limit derives `constrained`, quota_state stays `available`
  AC2  positive: seat with session headroom is pickable with a lease, session_headroom reported
       negative: seat at its session ceiling is excluded (session_ceiling_reached)
       negative: stale/absent concurrency evidence never fabricates headroom
  AC3  positive: max_concurrency=2 + 1 lease -> second lease issued, headroom 1
       negative: max_concurrency=2 + 2 leases -> derived signal full, lease refused,
                 snapshot equivalent to a provider-reported active=2/limit=2 signal
  AC4  exhausted-quota seat vs full-sessions seat distinguishable in /v1/status + /v1/availability
"""

import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from jsonschema import Draft202012Validator, FormatChecker  # noqa: E402

from metewright.api import availability_response, pick_document  # noqa: E402
from metewright.derive import format_time, snapshot_document, utc_now  # noqa: E402
from metewright.service import status_document  # noqa: E402
from metewright.store import LeaseUnavailableError, ObservationStore  # noqa: E402
from metewright.validation import validate_observation  # noqa: E402

RESULTS = []
SNAPSHOT_SCHEMA = Draft202012Validator(
    __import__("json").loads((ROOT / "schemas" / "snapshot.schema.json").read_text(encoding="utf-8")),
    format_checker=FormatChecker(),
)


def check(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail and not ok else ''}")


def obs(seat, signal_type, facts, now, *, unit, window=None, age=timedelta(0), ttl=timedelta(hours=1), n=0):
    observed = now - age
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-cc-{seat}-{signal_type}-{n}",
        "idempotency_key": f"concurrency-validation/{seat}/{signal_type}/{n}",
        "identity": {
            "provider": "claude",
            "account": None,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "concurrency-validation"},
        "observed_at": format_time(observed),
        "stale_after": format_time(observed + ttl),
        "signal": {"type": signal_type, "unit": unit, "window": window, "facts": facts},
    }


def quota(seat, now, used=10, limit=100, n=0):
    return obs(
        seat,
        "quota_usage",
        {"used": used, "limit": limit, "reset_at": format_time(now + timedelta(hours=5))},
        now,
        unit="requests",
        window={"kind": "rolling", "duration": "PT5H"},
        n=n,
    )


def sessions(seat, now, active, limit, **kwargs):
    return obs(seat, "concurrency", {"active": active, "limit": limit}, now, unit="concurrency", **kwargs)


def ingest(store, *observations):
    for observation in observations:
        errors = validate_observation(observation)
        if errors:
            raise SystemExit(f"fixture observation invalid: {errors}")
        store.ingest(observation)


def snap_errors(snapshot):
    return [error.message for error in SNAPSHOT_SCHEMA.iter_errors(snapshot)]


def candidate(document, seat):
    return next((c for c in document["candidates"] if c["identity"]["seat"] == seat), None)


def exclusion(document, seat):
    return next((e["reasons"] for e in document["excluded"] if e["identity"]["seat"] == seat), None)


def main():
    now = utc_now()
    store = ObservationStore(":memory:")
    config = {
        "seats": [
            {"provider": "claude", "seat": "roomy"},
            {"provider": "claude", "seat": "full"},
            {"provider": "claude", "seat": "stale"},
            {"provider": "claude", "seat": "absent"},
            {"provider": "claude", "seat": "drained"},
        ]
    }
    ingest(
        store,
        quota("roomy", now),
        sessions("roomy", now, active=1, limit=3),
        quota("full", now),
        sessions("full", now, active=3, limit=3),
        quota("stale", now),
        # Was "0 of 5 sessions" two hours ago; stale now and must not count.
        sessions("stale", now, active=0, limit=5, age=timedelta(hours=2), ttl=timedelta(minutes=5)),
        quota("absent", now),
        quota("drained", now, used=100, limit=100),
    )

    # ---- AC1: concurrency signal derives constrained while quota stays available
    keys = {seat: ("claude", None, seat) for seat in ("roomy", "full", "stale", "absent", "drained")}
    roomy = snapshot_document(keys["roomy"], store.observations_for_identity("claude", None, "roomy"), now)
    full = snapshot_document(keys["full"], store.observations_for_identity("claude", None, "full"), now)
    check(
        "AC1 positive: active<limit keeps seat available", roomy["state"]["value"] == "available", str(roomy["state"])
    )
    check(
        "AC1 negative: active>=limit derives constrained",
        full["state"]["value"] == "constrained" and full["constraint"] == "concurrency",
        f"state={full['state']['value']} constraint={full['constraint']}",
    )
    check("AC1 quota stays available under full sessions", full["quota_state"] == "available", full["quota_state"])
    check("AC1 snapshots validate against snapshot.schema.json", not snap_errors(roomy) and not snap_errors(full))

    # ---- AC2: pick with lease excludes seats at session ceiling, reports session_headroom
    advisory = pick_document(store, config, {}, now)
    roomy_c = candidate(advisory, "roomy")
    full_c = candidate(advisory, "full")
    check(
        "AC2 session_headroom reported per candidate",
        all("session_headroom" in c["facts"] for c in advisory["candidates"])
        and roomy_c is not None
        and roomy_c["facts"]["session_headroom"] == 2,
        str(roomy_c and roomy_c["facts"].get("session_headroom")),
    )
    check(
        "AC2 advisory pick de-ranks the full seat below the roomy seat",
        full_c is not None and roomy_c["rank"] < full_c["rank"] and full_c["facts"]["session_headroom"] == 0,
    )
    leased = pick_document(store, config, {"constraints": {"providers": ["claude"]}, "lease": {"ttl_seconds": 60}}, now)
    check(
        "AC2 positive: seat with active<limit is pickable with a lease",
        leased["lease"]["status"] == "active" and leased["lease"]["identity"]["seat"] == "roomy",
        str(leased["lease"]),
    )
    check(
        "AC2 negative: seat at ceiling excluded under lease",
        "session_ceiling_reached" in (exclusion(leased, "full") or []),
        str(exclusion(leased, "full")),
    )
    for seat in ("stale", "absent"):
        c = candidate(advisory, seat)
        check(
            f"AC2 negative: {seat} concurrency evidence fabricates no headroom",
            c is not None and c["facts"]["session_headroom"] is None and c["facts"]["session_limit"] is None,
            str(c and c["facts"]),
        )

    # ---- AC3: configured max_concurrency + N active leases == derived signal, no probe support
    store2 = ObservationStore(":memory:")
    ingest(store2, quota("leased", now), quota("reported", now), sessions("reported", now, active=2, limit=2))
    cfg2 = {
        "seats": [
            {"provider": "claude", "seat": "leased", "capabilities": {"max_concurrency": 2}},
            {"provider": "claude", "seat": "reported"},
        ]
    }
    lease_req = {"constraints": {"providers": ["claude"]}, "lease": {"ttl_seconds": 60}}
    first = pick_document(store2, cfg2, lease_req, now)
    after_one = candidate(pick_document(store2, cfg2, {}, now), "leased")
    second = pick_document(store2, cfg2, lease_req, now)
    check(
        "AC3 positive: max_concurrency=2 admits two cost-less leases",
        first["lease"]["status"] == "active"
        and second["lease"]["status"] == "active"
        and after_one["facts"]["session_headroom"] == 1,
        f"first={first['lease'].get('status')} second={second['lease'].get('status')}",
    )
    third = pick_document(store2, cfg2, lease_req, now)
    check(
        "AC3 negative: third lease refused at the ceiling (no double-booking)",
        third["lease"]["status"] == "unavailable" and "session_ceiling_reached" in (exclusion(third, "leased") or []),
        str(third["lease"]),
    )
    try:
        store2.issue_lease("claude", None, "leased", None, None, 60, now, None, max_concurrency=2)
        direct_refused = False
    except LeaseUnavailableError:
        direct_refused = True
    check("AC3 negative: store lease path refuses a full seat atomically", direct_refused)
    status2 = {s["identity"]["seat"]: s for s in status_document(store2, cfg2)["seats"]}
    derived_c, reported_c = status2["leased"], status2["reported"]
    same = ("state", "quota_state", "constraint")
    check(
        "AC3 lease-derived signal is equivalent to a provider-reported one",
        all(derived_c[k] == reported_c[k] for k in same)
        and {k: derived_c["concurrency"][k] for k in ("known", "active", "limit", "session_headroom", "full")}
        == {k: reported_c["concurrency"][k] for k in ("known", "active", "limit", "session_headroom", "full")}
        and derived_c["concurrency"]["provenance"]["source"] == "metewright-allocations",
        f"derived={derived_c['concurrency']} reported={reported_c['concurrency']}",
    )

    # ---- AC4: concurrency exhaustion vs quota exhaustion distinguishable
    status = {s["identity"]["seat"]: s for s in status_document(store, config)["seats"]}
    s_full, s_drained = status["full"], status["drained"]
    check(
        "AC4 /v1/status: full sessions -> constrained/concurrency, quota available",
        (s_full["state"], s_full["quota_state"], s_full["constraint"], s_full["concurrency"]["full"])
        == ("constrained", "available", "concurrency", True)
        and s_full["availability"]["basis"] == "session_ceiling",
        str({k: s_full[k] for k in ("state", "quota_state", "constraint", "availability")}),
    )
    check(
        "AC4 /v1/status: quota exhaustion -> exhausted, no concurrency constraint",
        (s_drained["state"], s_drained["quota_state"], s_drained["constraint"], s_drained["concurrency"]["full"])
        == ("exhausted", "exhausted", None, False),
        str({k: s_drained[k] for k in ("state", "quota_state", "constraint")}),
    )
    a_full = availability_response(store, config, "claude", "full", None, now)["snapshot"]
    a_drained = availability_response(store, config, "claude", "drained", None, now)["snapshot"]
    check(
        "AC4 /v1/availability distinguishes the two exhaustion classes",
        (a_full["constraint"], a_full["quota_state"]) == ("concurrency", "available")
        and (a_drained["constraint"], a_drained["quota_state"]) == (None, "exhausted")
        and not snap_errors(a_full)
        and not snap_errors(a_drained),
    )

    failed = RESULTS.count(False)
    print(f"{len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, TypeError, AttributeError) as exc:
        # Pre-feature builds lack quota_state/constraint/concurrency fields.
        print(f"FAIL concurrency capacity class surface missing: {type(exc).__name__}: {exc}")
        sys.exit(1)
