#!/usr/bin/env python3
"""Validate outcome-refined capability fit (gh-158) end to end over HTTP.

Requirements: a dev checkout with the `metewright` console script installed in
the running interpreter's venv (or on PATH). Fixtures: a throwaway config + DB
in a temp dir and a loopback `metewright serve` on a free port; both are torn
down on exit. No network beyond 127.0.0.1, no credentials, no shared state.

Usage: python scripts/validate_capability_fit.py   (exit 0 = all PASS)

Cases
  positive  fit report lands in the journal with foreign provenance intact
  positive  pick ranks a seat with positive reported fit above an equal-
            capability seat whose only fit evidence is stale (absent)
  positive  a negative fit keeps that seat below the positive-fit peer
  positive  seat detail shows declared capabilities and reported fit as
            separate, provenance-tagged blocks
  negative  declared capabilities still hard-gate: a high-fit, light-tier seat
            stays excluded from a heavy-tier pick
  negative  stale fit signals contribute nothing to ranking
  negative  malformed reports (bad outcome, missing orchestrator, bad fit)
            are rejected with 422; unknown allocation_id is 404
"""

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ORCH = "validator-orchestrator"
HEAVY = {"context_tokens": 200000, "model_tier": "heavy", "features": ["tools"]}
LIGHT = {"context_tokens": 32000, "model_tier": "light", "features": ["tools"]}


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok or not detail else f": {detail[:1500]}"))
    return bool(ok)


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota(seat, now):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-fit-validation-{seat}",
        "idempotency_key": f"fit-validation/{seat}",
        "identity": {
            "provider": "claude",
            "account": "work",
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "fit-validation"},
        "observed_at": iso(now),
        "stale_after": iso(now + timedelta(hours=1)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": 10, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
        },
    }


def wait_for_server(base, server):
    for _ in range(100):
        if server.poll() is not None:
            return False
        try:
            if request_json(base + "/v1/status")[0] == 200:
                return True
        except (OSError, json.JSONDecodeError):
            pass
        time.sleep(0.1)
    return False


def dig(value, *keys):
    """Null-safe nested lookup so a missing field is a FAIL, not a traceback."""
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and isinstance(key, int) and -len(value) <= key < len(value):
            value = value[key]
        else:
            return None
    return value


def ranked(pick):
    return [item["identity"]["seat"] for item in pick.get("candidates", [])]


def candidate(pick, seat):
    return next((item for item in pick.get("candidates", []) if item["identity"]["seat"] == seat), None)


def run(base):
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for seat in ("alpha", "beta", "small"):
        code, body = request_json(base + "/v1/observations", "POST", quota(seat, now))
        failures += not report(f"setup: quota fixture ingested for {seat}", code == 201, json.dumps(body))

    # Three exclusive leases (no cost => one per seat) yield an allocation_id per seat.
    allocations = {}
    for _ in range(3):
        code, body = request_json(base + "/v1/pick", "POST", {"lease": {"ttl_seconds": 60, "harness": "validator"}})
        lease = body.get("lease", {}) if code == 200 else {}
        if lease.get("status") == "active":
            allocations[lease["identity"]["seat"]] = lease["allocation_id"]
    failures += not report(
        "setup: one allocation issued per seat", set(allocations) == {"alpha", "beta", "small"}, json.dumps(allocations)
    )
    if set(allocations) != {"alpha", "beta", "small"}:
        return failures
    for allocation_id in allocations.values():
        request_json(f"{base}/v1/allocations/{allocation_id}/release", "POST", {})

    def fit(seat, payload):
        return request_json(f"{base}/v1/allocations/{allocations[seat]}/fit", "POST", payload)

    heavy_pick = {"requirements": {"model_tier": "heavy"}}
    code, baseline = request_json(base + "/v1/pick", "POST", heavy_pick)
    failures += not report(
        "setup: equal-capability heavy seats tie and alpha leads by name before any fit evidence",
        code == 200 and ranked(baseline) == ["alpha", "beta"],
        json.dumps(baseline),
    )

    # --- negative: stale fit ignored ------------------------------------------------
    stale_at = now - timedelta(days=2)
    code, stale = fit(
        "alpha", {"orchestrator": ORCH, "outcome": "success", "observed_at": iso(stale_at), "ttl_seconds": 3600}
    )
    failures += not report("setup: stale success fit accepted for alpha", code == 201, json.dumps(stale))

    # --- positive: fit report lands with foreign provenance -------------------------
    code, posted = fit(
        "beta", {"orchestrator": ORCH, "outcome": "success", "task_class": "refactor-L", "model": "claude-sonnet"}
    )
    provenance = posted.get("provenance", {})
    failures += not report(
        "positive: orchestrator fit report against allocation_id is ingested (201) with foreign provenance",
        code == 201
        and posted.get("allocation_id") == allocations["beta"]
        and posted.get("identity", {}).get("seat") == "beta"
        and provenance.get("kind") == "inferred"
        and provenance.get("source") == "orchestrator:" + ORCH,
        json.dumps(posted),
    )
    code, again = fit(
        "beta",
        {
            "orchestrator": ORCH,
            "outcome": "success",
            "task_class": "refactor-L",
            "model": "claude-sonnet",
            "observed_at": posted.get("observed_at"),
        },
    )
    failures += not report(
        "positive: identical re-post is idempotent (200 duplicate)",
        code == 200 and again.get("status") == "duplicate",
        json.dumps(again),
    )
    code, history = request_json(base + "/v1/history?signal=capability_signal&seat=beta")
    journaled = [r for r in history.get("readings", []) if r.get("observation_id") == posted.get("observation_id")]
    failures += not report(
        "positive: fit signal is in the journal with provenance + allocation join key intact",
        code == 200
        and len(journaled) == 1
        and dig(journaled, 0, "provenance", "source") == "orchestrator:" + ORCH
        and dig(journaled, 0, "provenance", "kind") == "inferred"
        and dig(journaled, 0, "facts", "allocation_id") == allocations["beta"]
        and dig(journaled, 0, "facts", "outcome") == "success",
        json.dumps(history),
    )

    code, reranked = request_json(base + "/v1/pick", "POST", heavy_pick)
    alpha, beta = candidate(reranked, "alpha"), candidate(reranked, "beta")
    failures += not report(
        "positive: pick ranks positive-fit beta above equal-capability alpha (fit absent)",
        code == 200 and ranked(reranked) == ["beta", "alpha"] and beta and dig(beta, "rank") == 1,
        json.dumps(reranked),
    )
    failures += not report(
        "positive: pick surfaces reported fit as advisory inference with foreign provenance",
        beta is not None
        and dig(beta, "inference", "reported_fit", "provenance", "kind") == "foreign"
        and "orchestrator:" + ORCH in (dig(beta, "inference", "reported_fit", "provenance", "sources") or [])
        and (dig(beta, "inference", "reported_fit", "rank_adjustment") or 0) > 0
        and "reported_fit_positive" in (dig(beta, "inference", "reasons") or [])
        and "reported_fit" not in (dig(beta, "facts") or {}),
        json.dumps(beta),
    )
    failures += not report(
        "negative: stale success fit on alpha contributes nothing (sample 0, stale 1, adjustment 0)",
        alpha is not None
        and dig(alpha, "inference", "reported_fit", "sample_count") == 0
        and dig(alpha, "inference", "reported_fit", "stale_count") == 1
        and dig(alpha, "inference", "reported_fit", "rank_adjustment") == 0,
        json.dumps(alpha),
    )

    code, _ = fit("alpha", {"orchestrator": ORCH, "outcome": "failure"})
    code2, after_negative = request_json(base + "/v1/pick", "POST", heavy_pick)
    alpha = candidate(after_negative, "alpha")
    failures += not report(
        "positive: negative fit lowers alpha's score but leaves it a candidate (ranking only, no exclusion)",
        code == 201
        and code2 == 200
        and ranked(after_negative) == ["beta", "alpha"]
        and (dig(alpha, "inference", "reported_fit", "rank_adjustment") or 0) < 0
        and "reported_fit_negative" in (dig(alpha, "inference", "reasons") or [])
        and (dig(alpha, "score") or 1e9) < (dig(candidate(baseline, "alpha"), "score") or 0),
        json.dumps(after_negative),
    )

    # --- negative: hard gate unchanged ---------------------------------------------
    for minutes in range(3):
        fit(
            "small",
            {
                "orchestrator": ORCH,
                "outcome": "success",
                "fit": 1.0,
                "observed_at": iso(now - timedelta(minutes=minutes)),
            },
        )
    code, gated = request_json(base + "/v1/pick", "POST", heavy_pick)
    small_excluded = next((e for e in gated.get("excluded", []) if e["identity"]["seat"] == "small"), None)
    failures += not report(
        "negative: high-fit light-tier seat is still excluded by declared capabilities (model_tier_below_requirement)",
        code == 200
        and "small" not in ranked(gated)
        and small_excluded is not None
        and "model_tier_below_requirement" in small_excluded["reasons"],
        json.dumps(gated),
    )

    # --- seat detail ---------------------------------------------------------------
    code, detail = request_json(base + "/v1/seats/claude/beta?account=work")
    declared = detail.get("declared_capabilities", {})
    reported = detail.get("reported_fit", {})
    failures += not report(
        "positive: seat detail shows declared capabilities and reported fit as separate provenance-tagged blocks",
        code == 200
        and declared.get("type") == "fact"
        and declared.get("provenance", {}).get("kind") == "declared"
        and declared.get("capabilities") == HEAVY
        and reported.get("type") == "inference"
        and reported.get("provenance", {}).get("kind") == "foreign"
        and reported.get("sample_count") == 1
        and reported.get("fit_score") == 1.0
        and dig(reported, "latest", -1, "provenance", "source") == "orchestrator:" + ORCH,
        json.dumps(detail),
    )
    code, alpha_detail = request_json(base + "/v1/seats/claude/alpha?account=work")
    failures += not report(
        "negative: alpha seat detail keeps stale fit out of fit_score",
        code == 200
        and dig(alpha_detail, "reported_fit", "sample_count") == 1
        and dig(alpha_detail, "reported_fit", "stale_count") == 1
        and dig(alpha_detail, "reported_fit", "fit_score") == 0.0,
        json.dumps(dig(alpha_detail, "reported_fit")),
    )

    # --- negative: input validation ------------------------------------------------
    bad_outcome = fit("beta", {"orchestrator": ORCH, "outcome": "great"})
    no_orch = fit("beta", {"outcome": "success"})
    bad_fit = fit("beta", {"orchestrator": ORCH, "outcome": "success", "fit": 1.5})
    unknown_field = fit("beta", {"orchestrator": ORCH, "outcome": "success", "quality": 9})
    failures += not report(
        "negative: malformed fit reports are rejected with 422 invalid_fit_report",
        all(
            code == 422 and body.get("error") == "invalid_fit_report"
            for code, body in (bad_outcome, no_orch, bad_fit, unknown_field)
        ),
        json.dumps([bad_outcome, no_orch, bad_fit, unknown_field]),
    )
    missing = request_json(
        base + "/v1/allocations/alloc-does-not-exist/fit", "POST", {"orchestrator": ORCH, "outcome": "success"}
    )
    failures += not report(
        "negative: fit report against an unknown allocation_id is 404",
        missing[0] == 404 and missing[1].get("error") == "allocation_not_found",
        json.dumps(missing),
    )
    return failures


def main():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = Path(tmp) / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        {"provider": "claude", "account": "work", "seat": "alpha", "capabilities": HEAVY},
                        {"provider": "claude", "account": "work", "seat": "beta", "capabilities": HEAVY},
                        {"provider": "claude", "account": "work", "seat": "small", "capabilities": LIGHT},
                    ],
                }
            )
        )
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(Path(tmp) / "mw.db"),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            if not report("setup: metewright serve starts on loopback", wait_for_server(base, server)):
                server.terminate()
                print(server.communicate(timeout=5)[1][-2000:])
                return 1
            failures = run(base)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
    print(("FAIL" if failures else "PASS") + f" validate_capability_fit: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
