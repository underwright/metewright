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


def seat(provider, partyline=None):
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
