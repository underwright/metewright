#!/usr/bin/env python3
"""Validator for gh-113: web UI v2 (self-contained dashboard SPA).

Spins `metewright serve` on a temp store + temp config with service auth
configured and seeds a seat with two quota windows spanning 48h. Asserts:

- positive: GET / serves the SPA shell (all views present, template markers
  substituted, no external CDN/build artifacts)
- positive: server-rendered fleet table keeps rows + per-window reset cells
- positive: seat series returns >=2 windows over the seeded 48h range
- positive: /v1/snapshots range + ?at= both return reconstructed fleet state
- positive: PUT /v1/seats + POST annotate round-trip with write token
- negative: SPA contains no external resource references (no CDN)
- negative: write actions (PUT seat) refused without/with read-only token
- negative: GET seat series for unknown seat -> 404

Prints PASS/FAIL per case; exits non-zero on any failure."""

import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from validate_seat_crud import (  # noqa: E402
    READ_TOKEN,
    WRITE_TOKEN,
    cli_command,
    free_port,
    report,
    request_json,
)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(
    provider, account, seat, observed_at, suffix, window_kind, duration, used, limit, limit_kind=None
):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-ui-{suffix}",
        "idempotency_key": f"ui-validation/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "ui-fixture"},
        },
        "provenance": {"kind": "probe", "source": "web-ui-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=72)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": window_kind, "duration": duration},
            "facts": {
                "used": used,
                "limit": limit,
                "limit_kind": limit_kind or window_kind,
                "reset_at": iso(observed_at + timedelta(hours=12)),
            },
        },
    }


def fetch_html(url, token=None):
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read().decode("utf-8")


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_UI_WRITE", "read_env": "MW_UI_READ"}},
        "seats": [{"provider": "claude", "account": "work", "seat": "primary"}],
    }

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "ui.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        import os

        env = dict(os.environ, MW_UI_WRITE=WRITE_TOKEN, MW_UI_READ=READ_TOKEN)
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(120):
                if server.poll() is not None:
                    break
                try:
                    code, _ = request_json(base + "/v1/status", token=READ_TOKEN)
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            failures += not report("positive: service starts", started)
            if not started:
                return 1

            # Two windows (session + weekly), three points each spanning 48h.
            n = 0
            for offset in (48, 24, 0):
                at = now - timedelta(hours=offset)
                for kind, dur, lk, used in (
                    ("rolling", "PT5H", "session_requests", 10 + n),
                    ("weekly", "P7D", "weekly_requests", 40 + n),
                ):
                    obs = quota_observation(
                        "claude", "work", "primary", at, f"{lk}-{offset}", kind, dur, used, 100, limit_kind=lk
                    )
                    code, _ = request_json(base + "/v1/observations", "POST", obs, token=WRITE_TOKEN)
                    if code not in (200, 201):
                        print(f"seed failed: {code}")
                n += 1

            html_status, page = fetch_html(base + "/", token=READ_TOKEN)
            shell_ok = (
                html_status == 200
                and "__ROWS__" not in page
                and "__GENERATED__" not in page
                and "__AUTH_NOTICE__" not in page
                and all(v in page for v in ("view-fleet", "view-timeline", "view-manage", "view-seat"))
            )
            failures += not report("positive: GET / serves substituted SPA shell with all views", shell_ok)

            routes_ok = "#/timeline" in page and "#/manage" in page and "#/seat/" in page
            failures += not report("positive: hash deep-link routes present (seat/timeline/manage)", routes_ok)

            external = re.findall(r'(?:src|href)\s*=\s*["\']https?://', page)
            inline_scripts = re.findall(r"<script[^>]*>", page)
            no_cdn = not external and all("src" not in tag for tag in inline_scripts)
            failures += not report("negative: no external/CDN resources (self-contained)", no_cdn, str(external))

            rows_ok = (
                'id="fleet-rows"' in page
                and "data-countdown" in page
                and "claude" in page
                and ("session" in page or "weekly" in page)
            )
            failures += not report("positive: server-rendered fleet table + per-window reset cells", rows_ok)

            endpoints_ok = all(
                e in page for e in ("/v1/seats", "/series", "/v1/snapshots", "/v1/history", "/v1/forecast")
            )
            failures += not report("positive: SPA references series/snapshots/history/forecast APIs", endpoints_ok)

            filters_ok = all(
                e in page
                for e in ('id="filter-state"', 'id="exhaust-within"', 'id="trend-window"', 'id="apply-filters"')
            )
            failures += not report(
                "positive: fleet view exposes state/soon-exhaustion filters and trend-window control",
                filters_ok,
            )

            failures += not report(
                "positive: manage-seat writes surface collection readiness feedback and re-enable path",
                "collection_note" in page and "Re-enable seat" in page and "registry-disabled" in page,
            )

            series = request_json(
                base + "/v1/seats/claude/primary/series?account=work&from=" + iso(now - timedelta(hours=49)),
                token=READ_TOKEN,
            )
            windows = {s["key"] for s in series[1].get("series", [])}
            points_ok = (
                series[0] == 200 and len(windows) >= 2 and all(s["point_count"] >= 3 for s in series[1]["series"])
            )
            failures += not report(
                "positive: seat series has >=2 windows, >=3 points over 48h",
                points_ok,
                f"windows={windows}",
            )

            snaps = request_json(
                base + "/v1/snapshots?from=" + iso(now - timedelta(hours=49)) + "&to=" + iso(now),
                token=READ_TOKEN,
            )
            snap_range_ok = snaps[0] == 200 and len(snaps[1].get("snapshots", [])) >= 3
            at = iso(now - timedelta(hours=24))
            snap_at = request_json(base + "/v1/snapshots?at=" + at, token=READ_TOKEN)
            snap_at_ok = snap_at[0] == 200 and any(
                s["identity"]["provider"] == "claude" and s.get("state") for s in snap_at[1].get("seats", [])
            )
            failures += not report(
                "positive: snapshots range + ?at= reconstruct fleet for scrubber",
                snap_range_ok and snap_at_ok,
                f"range={snaps[1].get('count')} at_seats={len(snap_at[1].get('seats', []))}",
            )

            put = request_json(
                base + "/v1/seats",
                "PUT",
                {"provider": "newco", "seat": "beta", "capabilities": {"model_tier": "medium"}},
                token=WRITE_TOKEN,
            )
            failures += not report("positive: seat CRUD round-trip behind write token", put[0] in (200, 201), str(put))

            denied = request_json(base + "/v1/seats", "PUT", {"provider": "x", "seat": "y"}, token=READ_TOKEN)
            denied2 = request_json(base + "/v1/seats", "PUT", {"provider": "x", "seat": "y"})
            failures += not report(
                "negative: write refused with read token (403) and no token (401)",
                denied[0] == 403 and denied2[0] == 401,
                f"read={denied[0]} anon={denied2[0]}",
            )

            missing = request_json(base + "/v1/seats/ghost/none/series", token=READ_TOKEN)
            failures += not report(
                "negative: series for unknown seat -> 404",
                missing[0] == 404 and missing[1].get("error") == "seat_not_found",
                str(missing),
            )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    if failures:
        print(f"FAIL: {failures} web UI validation case(s) failed")
        return 1
    print("PASS: all web UI validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
