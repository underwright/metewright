#!/usr/bin/env python3
"""Validator for the qoder probe truthfulness fix.

Drives `QoderUsageProbe` against a fake `qodercli` binary plus direct
`_map_prompt_output` calls. Asserts:

- negative (was a bug): TUI-style "reached your credit usage limit /
  upgrade your subscription" output is billing, NOT "available"
- negative (was a bug): non-OK, non-error output does not map to available
- positive: "OK" reply maps to an available seat_state
- positive: default model billing + working fallback model emits BOTH a
  billing_or_credits failure AND a degraded seat_state (not "available")
- positive: all-models-billing emits billing_or_credits only
- positive: 403 pricingUrl output still maps to billing_or_credits

Prints PASS/FAIL per case; exits non-zero on any failure."""

import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from validate_seat_crud import report  # noqa: E402

from metewright.probes import QoderUsageProbe  # noqa: E402

FAKE_QODERCLI = """#!/usr/bin/env bash
if [ "$1" = "--list-models" ]; then
  printf 'MODEL\\nEfficient\\nMiniMax-M4\\n'
  exit 0
fi
if [ "$1" = "-m" ]; then
  echo "OK"
  exit 0
fi
echo 'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}'
exit 0
"""

FAKE_ALL_DEAD = """#!/usr/bin/env bash
if [ "$1" = "--list-models" ]; then
  printf 'MODEL\\nEfficient\\n'
  exit 0
fi
echo 'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}'
exit 0
"""

OPTIONS = {
    "provider": "qoder",
    "account": "default",
    "seat": "primary",
    "node": "node-a",
    "harness": "qodercli",
    "timeout": 15,
}


def make_binary(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def signal_types(observations):
    return [(o["signal"]["type"], (o["signal"].get("facts") or {}).get("class")) for o in observations]


def main():
    failures = 0
    probe = QoderUsageProbe()

    # --- _map_prompt_output unit-level cases ---
    tui_text = (
        "x You've reached your credit usage limit. Please upgrade your "
        "subscription plan to get more resources. Report Issue (input /feedback)"
    )
    mapped = probe._map_prompt_output(tui_text, OPTIONS)
    kinds = signal_types(mapped or [])
    failures += not report(
        "positive: 'credit usage limit / upgrade subscription' is billing, not available",
        mapped is not None
        and ("failure_observation", "billing_or_credits") in kinds
        and not any(t == "seat_state" for t, _ in kinds),
        str(kinds),
    )

    garbage = probe._map_prompt_output("Connecting to service...\nPlease wait a moment.", OPTIONS)
    failures += not report(
        "negative: non-OK non-error output does not claim 'available'",
        garbage is None
        or not any(
            t == "seat_state" and (o["signal"].get("facts") or {}).get("state") == "available"
            for o in garbage
            for t in [o["signal"]["type"]]
        ),
        str(signal_types(garbage or [])),
    )

    ok = probe._map_prompt_output("OK", OPTIONS)
    ok_state = ok and any(
        o["signal"]["type"] == "seat_state" and (o["signal"].get("facts") or {}).get("state") == "available" for o in ok
    )
    failures += not report("positive: 'OK' reply maps to available", bool(ok_state), str(signal_types(ok or [])))

    billing = probe._map_prompt_output(
        'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}',
        OPTIONS,
    )
    failures += not report(
        "positive: 403 pricingUrl still maps to billing_or_credits",
        billing is not None and ("failure_observation", "billing_or_credits") in signal_types(billing),
    )

    # --- _cli_quota orchestration via fake binaries ---
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        binary = make_binary(tmp_path, "qodercli", FAKE_QODERCLI)
        result = probe.collect({**OPTIONS, "qoder_usage_probe_bin": binary})
        kinds = signal_types(result.observations)
        states = [
            (o["signal"].get("facts") or {}).get("state")
            for o in result.observations
            if o["signal"]["type"] == "seat_state"
        ]
        failures += not report(
            "positive: fallback-model path emits billing failure AND degraded state",
            ("failure_observation", "billing_or_credits") in kinds and states and all(s != "available" for s in states),
            f"kinds={kinds} states={states}",
        )

        dead = make_binary(tmp_path, "qodercli_dead", FAKE_ALL_DEAD)
        result_dead = probe.collect({**OPTIONS, "qoder_usage_probe_bin": dead})
        kinds_dead = signal_types(result_dead.observations)
        failures += not report(
            "positive: all-models-billing emits billing_or_credits only",
            ("failure_observation", "billing_or_credits") in kinds_dead
            and not any((o["signal"].get("facts") or {}).get("state") == "available" for o in result_dead.observations),
            str(kinds_dead),
        )

    if failures:
        print(f"FAIL: {failures} qoder probe validation case(s) failed")
        return 1
    print("PASS: all qoder probe validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
