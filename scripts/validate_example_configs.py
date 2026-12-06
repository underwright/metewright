#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path

from metewright.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def main():
    failures = 0
    configs = sorted((ROOT / "examples" / "config").glob("*.json")) + sorted(
        (ROOT / "examples" / "config" / "agents").glob("*.json")
    )
    expected_agents = {
        "codex",
        "claude",
        "antigravity",
        "kimi",
        "opencode",
        "command-code",
        "cline",
        "grok",
        "cursor",
        "qoder",
        "kilo",
        "perplexity",
        "awesomic",
    }
    seen = set()
    for path in configs:
        name = path.relative_to(ROOT)
        if path.name == "invalid-secret-key.json":
            continue
        try:
            config = load_config(str(path))
        except Exception as exc:
            failures += not report(f"positive: {name} loads", False, str(exc))
            continue
        valid = config.get("schema_version") == "metewright.config.v1" and isinstance(config.get("seats"), list)
        failures += not report(f"positive: {name} is a valid metewright config", valid)
        if path.parent.name == "agents":
            provider = config["seats"][0]["provider"]
            seen.add(provider)

    failures += not report(
        "positive: per-agent configs cover all AI agents from underwright install-ai-agents.sh",
        seen == expected_agents,
        f"seen={sorted(seen)}",
    )

    # negative: invalid secret-bearing config is rejected
    bad = ROOT / "examples" / "config" / "invalid-secret-key.json"
    try:
        load_config(str(bad))
        failures += not report("negative: invalid secret-bearing config is rejected", False, "loaded unexpectedly")
    except Exception as exc:
        failures += not report(
            "negative: invalid secret-bearing config is rejected",
            "secret" in str(exc).lower(),
            str(exc),
        )

    # smoke: monitor --from-config style config parses and can be used
    db = "/tmp/metewright-example-config-smoke.db"
    Path(db).unlink(missing_ok=True)
    # no probes in most agent configs, so just status works
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "metewright",
            "status",
            "--config",
            str(ROOT / "examples/config/ai-subscriptions.json"),
            "--db",
            db,
        ],
        text=True,
        capture_output=True,
    )
    failures += not report(
        "positive: ai-subscriptions config works with metewright status",
        result.returncode == 0,
        result.stderr or result.stdout[:200],
    )

    if failures:
        print(f"FAIL: {failures} example config case(s) failed")
        return 1
    print("PASS: all example config cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
