#!/usr/bin/env python3
"""Validator for gh-153: rate-limit (RPM/TPM) capacity class.

Requirements: the repo's Python deps (`pip install -e .` / `.venv`); no
network, no credentials. Fixtures: a temp config with three seats and a temp
SQLite journal; a loopback `metewright serve` on a free port. Teardown: the
server is terminated and the temp dir removed — no shared state is touched.

Cases (each prints PASS/FAIL; exit 1 on any FAIL):

- schema: `rate_limit` observations ingest via POST /v1/observations; a
  rate_limit signal with a non requests/tokens unit is rejected (negative).
- positive: a fresh `rate_limit` with remaining>0 leaves the seat `available`,
  and POST /v1/pick ranks it above an otherwise-equal seat at its ceiling.
- negative: a fresh `rate_limit` with remaining=0 floors the seat at
  `constrained` while its `quota_usage` window still reports `available`
  (rate ceiling is NOT quota exhaustion).
- negative: a stale rate_limit reading is labeled `stale` with
  remaining_ratio null — never fabricated as headroom — and a seat with no
  rate evidence reports `unknown`.
- GET /v1/quotas surfaces rate-limit windows per seat.
- probe emission: provider `x-ratelimit-*` / `retry-after` headers become
  schema-valid `rate_limit` observations; headers with no rate data emit none.

Before the gh-153 change the at-ceiling seat derives `available` and pick ties
on score, so the negative + ranking cases fail.

Run: python scripts/validate_rate_limit_class.py
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.probes import base_observation, rate_limit_observations  # noqa: E402
from metewright.validation import validate_observation  # noqa: E402

FAILURES: list[str] = []


def ok(name: str, cond: bool, detail: str = "") -> bool:
    print(f"{'PASS' if cond else 'FAIL'} {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)
    return cond


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http(url: str, method: str = "GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def options(seat: str, observed: datetime, stale_minutes: int, nonce: str) -> dict:
    return {
        "provider": "openai",
        "account": "work",
        "seat": seat,
        "observed_at": iso(observed),
        "stale_after": iso(observed + timedelta(minutes=stale_minutes)),
        "capture_nonce": nonce,
    }


def quota(seat: str, now: datetime) -> dict:
    return base_observation(
        options(seat, now, 60, f"q-{seat}"),
        {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "weekly", "duration": "P7D"},
            "facts": {"used": 100, "limit": 1000, "reset_at": iso(now + timedelta(days=3))},
        },
        "probe",
        "rate-validator",
    )


def rate(seat: str, observed: datetime, remaining, stale_minutes: int = 10, unit: str = "requests") -> dict:
    return base_observation(
        options(seat, observed, stale_minutes, f"r-{seat}-{remaining}-{unit}"),
        {
            "type": "rate_limit",
            "unit": unit,
            "window": {"kind": "rolling", "duration": "PT1M"},
            "facts": {"limit": 60, "remaining": remaining, "reset_at": iso(observed + timedelta(seconds=45))},
        },
        "probe",
        "rate-validator",
    )


def seat_of(document: dict, seat: str) -> dict:
    return next(s for s in document["seats"] if s["identity"]["seat"] == seat)


def main() -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    # Seats: `headroom` (rate remaining>0), `ceiling` (rate remaining=0),
    # `stale` (rate reading past stale_after), `none` (no rate evidence).
    seats = ["headroom", "ceiling", "stale", "none"]
    config = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "openai", "account": "work", "seat": seat} for seat in seats],
    }
    observations = [quota(seat, now) for seat in seats] + [
        rate("headroom", now, 42),
        rate("ceiling", now, 0),
        rate("stale", now - timedelta(minutes=30), 50, stale_minutes=5),
    ]

    # --- probe emission (pure) -------------------------------------------
    probe_opts = options("probe", now, 10, "probe")
    github = rate_limit_observations(
        probe_opts,
        "copilot",
        {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(now.timestamp()) + 600),
        },
    )
    ok(
        "probe: x-ratelimit-* headers emit a schema-valid rate_limit observation",
        len(github) == 1 and not validate_observation(github[0]) and github[0]["signal"]["facts"]["remaining"] == 0,
        json.dumps(github)[:300],
    )
    retry = rate_limit_observations(probe_opts, "devin", {"Retry-After": "30"}, rate_limited=True)
    ok(
        "probe: 429 retry-after emits an at-ceiling reading resetting after the delay",
        len(retry) == 1
        and retry[0]["signal"]["facts"]["remaining"] == 0
        and retry[0]["signal"]["facts"]["reset_at"] == iso(now + timedelta(seconds=30)),
        json.dumps(retry)[:300],
    )
    ok(
        "probe negative: headers without rate data emit nothing (no fabricated reading)",
        rate_limit_observations(probe_opts, "x", {"Content-Type": "application/json"}) == []
        and rate_limit_observations(probe_opts, "x", {"Retry-After": "30"}, rate_limited=False) == [],
    )

    bad = rate("ceiling", now, 0, unit="percent")
    ok("schema negative: rate_limit with unit=percent is rejected", bool(validate_observation(bad)))

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "metewright",
                "serve",
                "--db",
                str(tmp_path / "rl.db"),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(100):
                if server.poll() is not None:
                    break
                try:
                    started = http(base + "/v1/status")[0] == 200
                    break
                except OSError:
                    time.sleep(0.1)
            if not ok("server starts", started, server.stderr.read() if server.poll() is not None else ""):
                return 1

            results = [http(base + "/v1/observations", "POST", obs) for obs in observations]
            ok("rate_limit + quota observations ingest (201)", all(c == 201 for c, _ in results), str(results)[:400])
            code, body = http(base + "/v1/observations", "POST", bad)
            ok("ingest negative: invalid rate_limit unit refused over HTTP", code >= 400, f"{code} {body}")

            _, status = http(base + "/v1/status")
            headroom = seat_of(status, "headroom")
            ceiling = seat_of(status, "ceiling")
            stale = seat_of(status, "stale")
            none = seat_of(status, "none")

            # AC1 positive/negative.
            ok("positive: rate headroom seat derives available", headroom["state"] == "available", headroom["state"])
            ok(
                "negative: remaining=0 rate signal floors seat at constrained",
                ceiling["state"] == "constrained",
                ceiling["state"],
            )
            ok(
                "negative: quota window still reports available (not exhausted)",
                [w["state"] for w in ceiling["windows"]] == ["available"],
                json.dumps(ceiling["windows"])[:300],
            )
            ok(
                "ceiling seat availability returns at the rate window reset",
                ceiling["availability"]["at"] == iso(now + timedelta(seconds=45)),
                json.dumps(ceiling["availability"]),
            )

            # AC3: stale/absent never fabricated as headroom.
            stale_rl = stale["rate_limit"]
            ok(
                "negative: stale rate reading labeled stale, remaining_ratio null",
                stale_rl["status"] == "stale"
                and stale_rl["remaining_ratio"] is None
                and stale_rl["windows"][0]["status"] == "stale"
                and stale_rl["windows"][0]["fresh"] is False,
                json.dumps(stale_rl)[:300],
            )
            ok(
                "absent rate evidence labeled unknown",
                none["rate_limit"]["status"] == "unknown" and none["rate_limit"]["remaining_ratio"] is None,
                json.dumps(none["rate_limit"]),
            )
            ok("stale rate reading does not change seat state", stale["state"] == "available", stale["state"])

            # AC2: pick ranks headroom above ceiling.
            code, pick = http(base + "/v1/pick", "POST", {"constraints": {"providers": ["openai"]}})
            ranks = {c["identity"]["seat"]: c for c in pick.get("candidates", [])}
            ok(
                "positive: POST /v1/pick ranks rate-headroom seat above at-ceiling seat",
                code == 200
                and "headroom" in ranks
                and "ceiling" in ranks
                and ranks["headroom"]["rank"] < ranks["ceiling"]["rank"]
                and ranks["headroom"]["score"] > ranks["ceiling"]["score"],
                json.dumps({k: (v["rank"], v["score"]) for k, v in ranks.items()}),
            )
            if "headroom" in ranks and "ceiling" in ranks:
                ok(
                    "pick surfaces remaining rate budget per candidate",
                    ranks["headroom"]["facts"]["rate_limit"]["remaining_ratio"] == 0.7
                    and ranks["ceiling"]["facts"]["rate_limit"]["status"] == "at_ceiling"
                    and "rate_limit_at_ceiling" in ranks["ceiling"]["inference"]["reasons"],
                    json.dumps(ranks["ceiling"]["facts"]["rate_limit"])[:300],
                )

            # AC4: /v1/quotas surfaces rate windows per seat.
            _, quotas = http(base + "/v1/quotas")
            rows = [r for r in quotas["seats"] if r.get("kind") == "rate_limit"]
            by_seat = {r["seat"]: r for r in rows}
            ok(
                "GET /v1/quotas surfaces rate-limit windows per seat",
                {"openai/work/headroom", "openai/work/ceiling", "openai/work/stale"} <= set(by_seat)
                and by_seat["openai/work/ceiling"]["rate_status"] == "at_ceiling"
                and by_seat["openai/work/stale"]["freshness"] == "stale"
                and by_seat["openai/work/headroom"]["window"] == "rate · requests/PT1M",
                json.dumps(rows)[:400],
            )

            # Forecast shows rate windows alongside quota windows.
            _, forecast = http(base + "/v1/forecast?horizon=1h")
            fc = seat_of(forecast, "ceiling")
            ok(
                "GET /v1/forecast shows rate window + rate reset event",
                fc["facts"]["rate_limit"]["status"] == "at_ceiling"
                and any(e["event"] == "rate_limit_window_reset" for e in fc["timeline"]),
                json.dumps(fc)[:400],
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED")
        return 1
    print("\nAll rate-limit capacity class checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
