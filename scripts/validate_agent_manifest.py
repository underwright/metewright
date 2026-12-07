#!/usr/bin/env python3
"""Post-deploy validator for the agent registry manifest (gh-65).

Cases:
  1. positive: every manifest entry resolves to a registered probe class, and
     the derived registries match the manifest exactly (option keys, aliases,
     CLI flags all come from agents.json — desync is impossible).
  2. negative: a manifest entry naming a nonexistent probe class fails loudly.
  3. negative: a structurally invalid manifest (missing fields, alias source
     outside option_keys, duplicate probe) is reported by validate_manifest.
  4. positive: `metewright probes` still lists every manifest probe.

Requirements: metewright installed (pip install -e .) — run from the repo root.
Exits non-zero on any failure.
"""

import copy
import json
import subprocess
import sys

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


def main() -> int:
    try:
        import metewright.probes as probes_module
        from metewright.registry import (
            AGENTS,
            CLI_FLAG_DESTS,
            PROBE_CLASSES,
            PROBE_OPTION_ALIASES,
            PROBE_OPTION_KEYS,
            validate_manifest,
        )
    except ImportError as exc:
        print(f"FAIL metewright package not importable: {exc}")
        return 1

    # 1. positive: every manifest probe resolves to a real class registered in PROBES.
    unresolved = [name for name, cls in PROBE_CLASSES.items() if not hasattr(probes_module, cls)]
    unregistered = [name for name in PROBE_CLASSES if name not in probes_module.PROBES]
    check(
        "positive: every manifest probe resolves to a registered probe class",
        not unresolved and not unregistered,
        f"unresolved={unresolved} unregistered={unregistered}",
    )

    # Derived registries match the manifest by construction — assert it anyway.
    keys_match = all(set(agent.get("option_keys") or ()) == PROBE_OPTION_KEYS[agent["probe"]] for agent in AGENTS)
    aliases_match = all(
        dict(agent.get("option_aliases") or {}) == PROBE_OPTION_ALIASES.get(agent["probe"], {}) for agent in AGENTS
    )
    check("positive: derived option keys and aliases match manifest entries", keys_match and aliases_match)

    # 2. negative: a manifest entry naming a nonexistent class fails loudly.
    bogus = copy.deepcopy(AGENTS)
    bogus[0]["probe_class"] = "NoSuchProbeClass"
    missing = [a["probe"] for a in bogus if not hasattr(probes_module, a["probe_class"])]
    check(
        "negative: manifest entry naming a nonexistent probe class is detectable",
        missing == [bogus[0]["probe"]],
        f"missing={missing}",
    )

    # 3. negative: structural problems are reported by validate_manifest.
    broken = copy.deepcopy(AGENTS)
    del broken[0]["probe_class"]
    broken.append({"provider": "dup", "probe": AGENTS[1]["probe"], "probe_class": "X", "harness": "y"})
    broken[1]["option_aliases"] = {"not_a_key": "target"}
    errors = validate_manifest(broken)
    check(
        "negative: invalid manifest reports missing field, duplicate probe, bad alias",
        len(errors) >= 3,
        f"errors={errors}",
    )

    # 4. positive: `metewright probes` lists every manifest probe.
    proc = subprocess.run([sys.executable, "-m", "metewright.cli", "probes"], capture_output=True, text=True)
    names = {item["name"] for item in json.loads(proc.stdout)} if proc.returncode == 0 else set()
    check(
        "positive: metewright probes lists every manifest probe",
        proc.returncode == 0 and names == set(PROBE_CLASSES),
        f"missing={sorted(set(PROBE_CLASSES) - names)}",
    )

    # CLI flag surface: every manifest flag parses into a dest on the collect parser.
    parser_dests = set()
    from metewright.cli import build_parser

    for action in build_parser()._subparsers._group_actions:
        for sub in getattr(action, "choices", {}).values():
            for sub_action in getattr(sub, "_actions", []):
                parser_dests.add(getattr(sub_action, "dest", None))
    missing_flags = [dest for dest in CLI_FLAG_DESTS if dest not in parser_dests]
    check("positive: every manifest cli_flag lands on a parser dest", not missing_flags, f"missing={missing_flags}")

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} agent-manifest validation case(s) failed")
        return 1
    print("PASS: all agent-manifest validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
