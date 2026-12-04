#!/usr/bin/env python3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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


def main() -> int:
    ok = print_result("positive: repository hygiene baseline is present", check_repo(ROOT), True)
    with tempfile.TemporaryDirectory() as tmp:
        negative_errors = check_repo(Path(tmp))
    ok = print_result("negative: incomplete repository is rejected", negative_errors, False) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
