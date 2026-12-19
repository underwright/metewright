#!/usr/bin/env python3
"""Validate `metewright pick` / `pick --command` (gh-165).

Covers the partyline launch-command path: seats carry an optional
`partyline` object (`command`, `unrestricted_args`) in config; pick
candidates surface it; `pick --command` renders the assembled command
for the top candidate.

Run: python scripts/validate_pick_command.py
"""

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(db, cfg, command, *args):
    return subprocess.run(
        [*cli(), command, "--db", str(db), "--config", str(cfg), *args],
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def seat(provider, partyline=None, capabilities=None):
    entry = {
        "provider": provider,
        "account": "default",
        "seat": "primary",
        "node": "validation-node",
        "harness": provider,
        "probes": [{"name": "codex-appserver-probe"}],
    }
    if partyline is not None:
        entry["partyline"] = partyline
    if capabilities is not None:
        entry["capabilities"] = capabilities
    return entry


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        db = tmp / "mw.db"
        cfg = tmp / "config.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        seat("kimi", {"command": "kimi-pl", "unrestricted_args": ["--yolo"]}),
                        seat("claude"),
                    ],
                }
            )
        )

        # positive: pick --command renders the configured command + args
        result = run(db, cfg, "pick", "--command", "--providers", "kimi")
        failures += not report(
            "positive: pick --command prints the partyline command for the picked seat",
            result.returncode == 0 and result.stdout.strip() == "kimi-pl --yolo",
            f"rc={result.returncode} out={result.stdout.strip()!r} err={result.stderr.strip()!r}",
        )

        # positive: arg with whitespace is shell-quoted, not split
        cfg2 = tmp / "config2.json"
        cfg2.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        seat("kimi", {"command": "kimi-pl", "unrestricted_args": ["--yolo", "--reason some task"]})
                    ],
                }
            )
        )
        result = run(db, cfg2, "pick", "--command", "--providers", "kimi")
        failures += not report(
            "positive: unrestricted args are shell-quoted in the emitted command",
            result.returncode == 0 and result.stdout.strip() == "kimi-pl --yolo '--reason some task'",
            f"rc={result.returncode} out={result.stdout.strip()!r}",
        )

        # negative: picked seat without partyline.command fails clearly
        result = run(db, cfg, "pick", "--command", "--providers", "claude")
        failures += not report(
            "negative: picked seat without partyline.command exits non-zero with clear message",
            result.returncode != 0 and "no partyline.command" in result.stderr,
            f"rc={result.returncode} err={result.stderr.strip()!r}",
        )

        # negative: no eligible candidates exits non-zero
        result = run(db, cfg, "pick", "--command", "--providers", "nonexistent")
        failures += not report(
            "negative: no eligible candidates exits non-zero",
            result.returncode != 0 and "no eligible candidates" in result.stderr,
            f"rc={result.returncode} err={result.stderr.strip()!r}",
        )

        # positive: default pick output lists ranked candidates with commands
        result = run(db, cfg, "pick")
        failures += not report(
            "positive: pick lists ranked candidates with launch commands",
            result.returncode == 0 and "kimi-pl --yolo" in result.stdout and "command=-" in result.stdout,
            f"rc={result.returncode} out={result.stdout[:200]!r}",
        )

        # positive: --json emits the pick document with the partyline field
        result = run(db, cfg, "pick", "--json", "--providers", "kimi")
        document = json.loads(result.stdout) if result.returncode == 0 else {}
        candidate = (document.get("candidates") or [{}])[0]
        failures += not report(
            "positive: pick --json surfaces partyline on candidates",
            candidate.get("partyline", {}).get("command") == "kimi-pl",
            json.dumps(candidate.get("partyline")),
        )

        # workload/requirements selection -------------------------------------
        cfg4 = tmp / "config4.json"
        cfg4.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        seat("heavy-seat", {"command": "heavy-pl"}, {"model_tier": "heavy"}),
                        seat("light-seat", {"command": "light-pl"}, {"model_tier": "light"}),
                    ],
                    "workloads": {"triage": {"model_tier": "light"}},
                }
            )
        )

        # positive: --workload design maps to the heavy tier and excludes light seats
        result = run(db, cfg4, "pick", "--command", "--workload", "design")
        failures += not report(
            "positive: --workload design requires heavy tier and picks the heavy seat",
            result.returncode == 0 and result.stdout.strip() == "heavy-pl",
            f"rc={result.returncode} out={result.stdout.strip()!r} err={result.stderr.strip()!r}",
        )
        result = run(db, cfg4, "pick", "--json", "--workload", "design")
        document = json.loads(result.stdout) if result.returncode == 0 else {}
        excluded_reasons = [item.get("reasons") for item in document.get("excluded", [])]
        failures += not report(
            "positive: light seat excluded with model_tier_below_requirement",
            ["model_tier_below_requirement"] in excluded_reasons,
            json.dumps(excluded_reasons),
        )

        # positive: config-defined workload name resolves (light is a minimum —
        # the heavy seat still qualifies, so constrain to assert the mapping)
        result = run(db, cfg4, "pick", "--command", "--providers", "light-seat", "--workload", "triage")
        failures += not report(
            "positive: config workloads entry names a pick requirement set",
            result.returncode == 0 and result.stdout.strip() == "light-pl",
            f"rc={result.returncode} out={result.stdout.strip()!r}",
        )

        # positive: explicit --model-tier overrides the workload-derived tier
        result = run(
            db, cfg4, "pick", "--command", "--providers", "light-seat", "--workload", "design", "--model-tier", "light"
        )
        failures += not report(
            "positive: explicit --model-tier overrides the workload default",
            result.returncode == 0 and result.stdout.strip() == "light-pl",
            f"rc={result.returncode} out={result.stdout.strip()!r}",
        )

        # negative: no capacity for the workload — failure explains why + when
        reset_at = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        attest = run(
            db,
            cfg4,
            "attest",
            "--provider",
            "heavy-seat",
            "--account",
            "default",
            "--seat",
            "primary",
            "--state",
            "exhausted",
            "--reset-at",
            reset_at,
            "--reason",
            "validation",
        )
        result = run(db, cfg4, "pick", "--command", "--workload", "design")
        failures += not report(
            "negative: no capacity for workload reports reasons + earliest reset",
            attest.returncode == 0
            and result.returncode != 0
            and "state_exhausted" in result.stderr
            and "earliest capacity reset" in result.stderr,
            f"attest_rc={attest.returncode} rc={result.returncode} err={result.stderr.strip()!r}",
        )
        result = run(db, cfg4, "pick", "--workload", "design")
        failures += not report(
            "negative: human pick output aggregates exclusion reasons",
            result.returncode == 0
            and "state_exhausted x1" in result.stdout
            and "no eligible candidates" in result.stdout,
            f"rc={result.returncode} out={result.stdout.strip()[:200]!r}",
        )

        # negative: unknown workload name fails with the known list
        result = run(db, cfg4, "pick", "--workload", "explode")
        failures += not report(
            "negative: unknown workload name lists known workloads",
            result.returncode != 0 and "triage" in result.stderr and "design" in result.stderr,
            f"rc={result.returncode} err={result.stderr.strip()!r}",
        )

        # negative: malformed workloads entry rejected at load time
        cfg5 = tmp / "config5.json"
        cfg5.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [seat("kimi")],
                    "workloads": {"x": {"model_tier": "ultra"}},
                }
            )
        )
        result = run(db, cfg5, "pick")
        failures += not report(
            "negative: invalid workload model_tier rejected by config validation",
            result.returncode != 0 and "model_tier" in result.stderr,
            f"rc={result.returncode} err={result.stderr.strip()[:160]!r}",
        )

        # negative: malformed partyline config is rejected at load time
        cfg3 = tmp / "config3.json"
        cfg3.write_text(
            json.dumps(
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [seat("kimi", {"command": "kimi-pl", "unrestricted_args": "yolo"})],
                }
            )
        )
        result = run(db, cfg3, "pick")
        failures += not report(
            "negative: non-list unrestricted_args rejected by config validation",
            result.returncode != 0 and "unrestricted_args" in result.stderr,
            f"rc={result.returncode} err={result.stderr.strip()[:160]!r}",
        )

    if failures:
        print(f"FAIL: {failures} pick-command validation case(s) failed")
        return 1
    print("PASS: all pick-command validation cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
