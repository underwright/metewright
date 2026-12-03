#!/usr/bin/env python3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "quota-collection-research.md"

REQUIRED_SECTIONS = [
    "# Quota collection research",
    "## Collection tiers",
    "## Per-harness/provider matrix",
    "## Prior-art findings",
    "## Design decisions validated",
    "## Collector implementation implications for #16",
    "## Sources",
]
REQUIRED_PROVIDERS = [
    "Claude Code / Anthropic subscription",
    "Codex CLI / ChatGPT subscription",
    "Copilot CLI / GitHub Copilot",
    "Antigravity / Google model pools",
    "Cursor",
    "Grok CLI / SuperGrok",
    "OpenCode Go",
    "OpenCode Zen",
    "Z.AI / GLM Coding Plan",
    "Devin CLI/app",
]
REQUIRED_PRIOR_ART = ["cclimits", "agent-usage", "OpenQuota", "quota-balancer", "aiuse"]
REQUIRED_DECISIONS = [
    "Harness-local probes are necessary",
    "Read-only beats clever refresh in v1",
    "No generative probes in v1",
    "Reset extraction remains separate",
    "Balances are not windows",
    "Internal endpoints need versioned, fixture-tested adapters",
]
REQUIRED_RECOMMENDATIONS = [
    "claude-code-usage-probe",
    "codex-appserver-probe",
    "copilot-internal-user-probe",
]


def check_document(path: Path) -> list[str]:
    if not path.is_file():
        return [f"{path} is missing"]
    text = path.read_text(encoding="utf-8")
    errors = []
    for group_name, required in [
        ("section", REQUIRED_SECTIONS),
        ("provider", REQUIRED_PROVIDERS),
        ("prior art", REQUIRED_PRIOR_ART),
        ("design decision", REQUIRED_DECISIONS),
        ("v1 recommendation", REQUIRED_RECOMMENDATIONS),
    ]:
        for item in required:
            if item not in text:
                errors.append(f"missing {group_name}: {item}")
    if text.count("|---") < 2:
        errors.append("collection tier/provider matrices are missing or malformed")
    if "http" not in text or "github.com" not in text:
        errors.append("sources do not include clickable references")
    return errors


def report(name: str, errors: list[str], expect_valid: bool) -> bool:
    valid = not errors
    passed = valid == expect_valid
    print(f"{'PASS' if passed else 'FAIL'} {name} ({'valid' if valid else 'invalid'})")
    for error in errors[:10]:
        print(f"  - {error}")
    if len(errors) > 10:
        print(f"  - ... {len(errors) - 10} more")
    return passed


def main() -> int:
    ok = report("positive: collection research covers required matrix and decisions", check_document(DOC), True)
    with tempfile.TemporaryDirectory() as tmp:
        negative_errors = check_document(Path(tmp) / "quota-collection-research.md")
    ok = report("negative: missing research document is rejected", negative_errors, False) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
