"""Agent registry as data (gh-65).

`metewright/agents.json` is the single manifest every derived list comes from:
probe registry, config option keys/aliases, CLI flag surface, and validator
expectations. Adding an agent = manifest entry + probe class, nothing else.
"""

import json
from importlib.resources import files

from metewright.source_trust import validate_source_trust_entry

REQUIRED_FIELDS = {"provider", "probe", "probe_class", "harness"}


def load_agents() -> list[dict]:
    raw = files("metewright").joinpath("agents.json").read_text(encoding="utf-8")
    return json.loads(raw)["agents"]


def validate_manifest(agents: list[dict]) -> list[str]:
    """Structural checks on a manifest payload; returns a list of errors."""
    errors = []
    seen = set()
    for index, agent in enumerate(agents):
        path = f"agents[{index}]"
        missing = REQUIRED_FIELDS - set(agent)
        if missing:
            errors.append(f"{path}: missing required field(s) {sorted(missing)}")
            continue
        probe = agent["probe"]
        if probe in seen:
            errors.append(f"{path}: duplicate probe name {probe!r}")
        seen.add(probe)
        aliases = agent.get("option_aliases") or {}
        keys = set(agent.get("option_keys") or ())
        for source, target in aliases.items():
            if source not in keys:
                errors.append(f"{path}: option alias source {source!r} is not in option_keys")
        for flag in agent.get("cli_flags") or []:
            if "name" not in flag:
                errors.append(f"{path}: cli_flags entry missing 'name'")
        errors.extend(f"{path}: {error}" for error in validate_source_trust_entry(agent))
    return errors


AGENTS = load_agents()
_manifest_errors = validate_manifest(AGENTS)
if _manifest_errors:
    raise ValueError(f"agents.json manifest invalid: {_manifest_errors}")

AGENT_BY_PROBE = {agent["probe"]: agent for agent in AGENTS}
KNOWN_PROBES = frozenset(AGENT_BY_PROBE)
PROBE_OPTION_KEYS = {agent["probe"]: set(agent.get("option_keys") or ()) for agent in AGENTS}
PROBE_OPTION_ALIASES = {
    agent["probe"]: dict(agent["option_aliases"]) for agent in AGENTS if agent.get("option_aliases")
}
PROBE_CLASSES = {agent["probe"]: agent["probe_class"] for agent in AGENTS}

CLI_FLAGS = []
_seen_flags = set()
for _agent in AGENTS:
    for _flag in _agent.get("cli_flags") or []:
        if _flag["name"] not in _seen_flags:
            _seen_flags.add(_flag["name"])
            CLI_FLAGS.append(_flag)
CLI_FLAG_DESTS = [flag["name"] for flag in CLI_FLAGS]


def expected_example_configs() -> set[str]:
    """Repo-relative example config paths every registry agent declares.

    Keyed by file path, not provider: local-runtime seats intentionally use
    `provider=local-<runtime>` (docs/local-compute.md) rather than the
    registry's generic provider key, so provider-string equality is the wrong
    coverage check.
    """
    return {agent["example_config"] for agent in AGENTS if agent.get("example_config")}
