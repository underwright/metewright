#!/usr/bin/env python3
"""Repository hygiene: license, contribution conventions, CI wiring.

Validator-wiring completeness scan (gh-175): every scripts/validate_*.py must
either be referenced in .github/workflows/ci.yml or carry a `manual-only:`
reason in its module docstring, so a validator can never again merge
unwired and silently rot. Validators that need hardware, credentials,
or a live deployment annotate manual-only with the reason instead.
"""

import ast
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def scan_validator_wiring(root: Path) -> list[str]:
    """Validate_*.py files must be wired into ci.yml or annotated manual-only.

    Returns one error per offending validator. Empty when the workflow file is
    absent — the missing workflow is its own error in check_repo.
    """
    errors = []
    workflow_path = root / ".github" / "workflows" / "ci.yml"
    if not workflow_path.is_file():
        return errors
    workflow = workflow_path.read_text(encoding="utf-8", errors="replace")
    scripts_dir = root / "scripts"
    if not scripts_dir.is_dir():
        return errors
    for path in sorted(scripts_dir.glob("validate_*.py")):
        if path.name in workflow:
            continue
        try:
            docstring = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8", errors="replace"))) or ""
        except SyntaxError:
            docstring = ""
        if "manual-only" not in docstring.lower():
            errors.append(f"{path.name} is neither wired into ci.yml nor annotated manual-only in its docstring")
    return errors


def check_repo(root: Path) -> list[str]:
    errors = []
    license_path = root / "LICENSE"
    if not license_path.is_file():
        errors.append("LICENSE is missing")
    else:
        license_text = license_path.read_text(encoding="utf-8", errors="replace")
        if "Apache License" not in license_text or "Version 2.0" not in license_text:
            errors.append("LICENSE does not identify Apache License 2.0")

    contributing_path = root / "CONTRIBUTING.md"
    if not contributing_path.is_file():
        errors.append("CONTRIBUTING.md is missing")
    else:
        contributing = contributing_path.read_text(encoding="utf-8", errors="replace")
        for phrase in ["positive case", "negative case", "PASS", "FAIL", "exit non-zero"]:
            if phrase not in contributing:
                errors.append(f"CONTRIBUTING.md validation convention missing phrase: {phrase}")

    workflow_path = root / ".github" / "workflows" / "ci.yml"
    if not workflow_path.is_file():
        errors.append(".github/workflows/ci.yml is missing")
    else:
        workflow = workflow_path.read_text(encoding="utf-8", errors="replace")
        for command in [
            "python -m compileall -q scripts",
            "python -m compileall -q metewright",
            "python scripts/validate_snapshot.py",
            "python scripts/validate_observation.py",
            "python scripts/validate_service_scaffold.py",
            "python scripts/validate_collection_research.py",
            "python scripts/validate_collector.py",
            "python scripts/validate_antigravity.py",
            "python scripts/validate_status_probes.py",
            "python scripts/validate_monitor.py",
            "python scripts/validate_codex.py",
            "python scripts/validate_copilot.py",
            "python scripts/validate_muse.py",
            "python scripts/validate_security.py",
            "python scripts/validate_api.py",
            "python scripts/validate_prediction.py",
            "python scripts/validate_capabilities.py",
            "python scripts/validate_metrics.py",
            "python scripts/validate_reset_times.py",
            "python scripts/validate_mcp.py",
            "python scripts/validate_allocation.py",
            "python scripts/validate_dashboard.py",
            "python scripts/validate_mvp_e2e.py",
            "python scripts/validate_packaging.py",
            "python scripts/validate_repo_hygiene.py",
            "ruff check metewright scripts",
            "ruff format --check metewright scripts",
        ]:
            if command not in workflow:
                errors.append(f"CI workflow missing command: {command}")
    errors.extend(scan_validator_wiring(root))

    readme_path = root / "README.md"
    if not readme_path.is_file():
        errors.append("README.md is missing")
    else:
        readme = readme_path.read_text(encoding="utf-8", errors="replace")
        if "actions/workflows/ci.yml/badge.svg" not in readme:
            errors.append("README.md missing CI badge")
        if "License-Apache%202.0-blue.svg" not in readme:
            errors.append("README.md missing license badge")
        if "Apache-2.0 — see [LICENSE](LICENSE)." not in readme:
            errors.append("README.md license section does not point at LICENSE")
    return errors


def print_result(label: str, errors: list[str], expect_valid: bool) -> bool:
    valid = not errors
    passed = valid == expect_valid
    print(f"{'PASS' if passed else 'FAIL'} {label} ({'valid' if valid else 'invalid'})")
    for error in errors[:8]:
        print(f"  - {error}")
    if len(errors) > 8:
        print(f"  - ... {len(errors) - 8} more")
    return passed


def _scan_fixture(with_annotation: bool) -> tuple[Path, tempfile.TemporaryDirectory]:
    """Minimal tree: one validator + a workflow that does not reference it."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "scripts").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    doc = '"""manual-only: needs physical hardware"""\n' if with_annotation else '"""no annotation"""\n'
    (root / "scripts" / "validate_fake.py").write_text(doc, encoding="utf-8")
    (root / ".github" / "workflows" / "ci.yml").write_text("jobs: {}\n", encoding="utf-8")
    return root, tmp


def main() -> int:
    ok = print_result("positive: repository hygiene baseline is present", check_repo(ROOT), True)
    with tempfile.TemporaryDirectory() as tmp:
        negative_errors = check_repo(Path(tmp))
    ok = print_result("negative: incomplete repository is rejected", negative_errors, False) and ok
    scan_errors = scan_validator_wiring(ROOT)
    ok = print_result("positive: every validator is wired or annotated manual-only", scan_errors, True) and ok
    root, tmp = _scan_fixture(with_annotation=False)
    with tmp:
        wired_errors = scan_validator_wiring(root)
    ok = print_result("negative: unwired unannotated validator is rejected", wired_errors, False) and ok
    root, tmp = _scan_fixture(with_annotation=True)
    with tmp:
        annotated_errors = scan_validator_wiring(root)
    ok = print_result("positive: manual-only annotation satisfies the scan", annotated_errors, True) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
