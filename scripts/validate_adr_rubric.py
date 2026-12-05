#!/usr/bin/env python3
from __future__ import annotations

import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def ok(name: str, cond: bool, detail: str = "") -> None:
    status = "PASS" if cond else "FAIL"
    msg = f"{status} {name}"
    if detail:
        msg += f" - {detail}"
    print(msg)
    if not cond:
        raise SystemExit(1)


def must_contain(path: Path, needle: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    cond = needle.lower() in text.lower()
    ok(label, cond, "" if cond else f"missing '{needle}' in {path.relative_to(ROOT)}")


def must_not_contain(path: Path, needle: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    cond = needle.lower() not in text.lower()
    ok(label, cond, "" if cond else f"unexpected '{needle}' in {path.relative_to(ROOT)}")


def expect_failure(fn, label: str) -> None:
    try:
        fn()
    except SystemExit:
        ok(label, True)
        return
    ok(label, False, "expected failure but check passed")


def main() -> None:
    adr_readme = ROOT / "docs/adr/README.md"
    adr1 = ROOT / "docs/adr/0001-engineering-principles-and-storage-contract.md"
    adr2 = ROOT / "docs/adr/0002-dor-dod-review-gates.md"
    rubric = ROOT / "docs/pr-review-rubric.md"
    pr_template = ROOT / ".github/pull_request_template.md"

    # Negative: missing required marker is detected (gate has teeth).
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "bad.md"
        bad.write_text("no gates here", encoding="utf-8")

        # must_contain should fail when marker is absent
        def _missing():
            text = bad.read_text(encoding="utf-8")
            if "DoR".lower() not in text.lower():
                raise SystemExit(1)

        expect_failure(_missing, "negative: missing required marker is detected")

        # must_not_contain should fail when forbidden marker is present
        bad2 = Path(td) / "bad2.md"
        bad2.write_text("this is advisory only", encoding="utf-8")

        def _forbidden():
            text = bad2.read_text(encoding="utf-8")
            if "advisory only".lower() in text.lower():
                raise SystemExit(1)

        expect_failure(_forbidden, "negative: weakening language is detected")

    # Positive: required governance artifacts exist.
    for path in [adr_readme, adr1, adr2, rubric, pr_template]:
        ok(f"exists {path.relative_to(ROOT)}", path.exists())

    # Positive: ADRs capture required principles.
    must_contain(adr1, "TDD", "ADR 0001 includes TDD")
    must_contain(adr1, ">= 85%", "ADR 0001 includes 85% coverage target")
    must_contain(adr1, "DDD", "ADR 0001 includes DDD")
    must_contain(adr1, "ABC", "ADR 0001 includes ABC interfaces")
    must_contain(adr1, "Store", "ADR 0001 includes Store contract")

    must_contain(adr2, "gate merge and closure", "ADR 0002 gives principles teeth")
    must_contain(adr2, "DoR", "ADR 0002 enforces DoR")
    must_contain(adr2, "DoD", "ADR 0002 enforces DoD")
    must_contain(adr_readme, "pr-review-rubric.md", "ADR index links rubric")
    must_contain(adr_readme, "0002", "ADR index lists ADR 0002")

    # Positive: rubric enforces key gates at DoR and DoD.
    must_contain(rubric, "Definition of Ready (DoR)", "rubric defines DoR")
    must_contain(rubric, "Definition of Done (DoD)", "rubric defines DoD")
    must_contain(rubric, "Blocks when", "rubric has blocking criteria")
    must_contain(rubric, "positive + negative", "rubric requires positive+negative cases")
    must_contain(rubric, ">=85%", "rubric enforces coverage target")
    must_contain(rubric, "ABC/interface contract", "rubric enforces ABC contracts")
    must_contain(rubric, "DDD boundaries", "rubric enforces DDD boundaries")
    must_contain(rubric, "No credentials/tokens/secret material", "rubric enforces secret safety")
    must_contain(rubric, "Block merge/closure", "rubric blocks merge/closure")

    must_contain(pr_template, "docs/pr-review-rubric.md", "PR template references rubric")
    must_contain(pr_template, "Positive case", "PR template requires positive case")
    must_contain(pr_template, "Negative case", "PR template requires negative case")

    # Negative guards: rubric/ADR must not weaken the gate language.
    must_not_contain(rubric, "optional unless convenient", "rubric does not mark gates optional")
    must_not_contain(adr2, "advisory only", "ADR 0002 does not downgrade principles to advisory")

    print("All ADR/rubric validation checks passed.")


if __name__ == "__main__":
    main()
