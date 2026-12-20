# Contributing

Metewright is an open-source capacity-intelligence service. Contributions should
preserve the project's central discipline: facts, inference, and unknowns are
always distinguished, and credentials never enter the service.

## Workflow

1. Pick or file a GitHub issue before substantial work.
2. Branch from `main` using a descriptive branch such as
   `feat/gh-12-repo-hygiene`.
3. Keep changes scoped to the issue and open a pull request when ready.
4. Run local validation before pushing. Do not commit credentials, tokens,
   `.partyline/` configuration, or harness-local secret material.

## Design principles and review gates (DoR/DoD)

Design recommendations have teeth when they gate merge and closure. Follow the
accepted ADRs in [`docs/adr/`](docs/adr/README.md) and the
[PR review rubric](docs/pr-review-rubric.md).

- **DoR (before implementation/review-ready):** define acceptance criteria,
  name positive+negative test cases, name the validation command/script, identify
  the DDD layer and ABC/interface impact, and note schema/security risks.
- **DoD (before merge/closure):** provide passing validation evidence, coverage
  evidence (>=85% target for changed/new `metewright/` code), updated docs/ADR
  for significant decisions, and security/compatibility checks.
- PRs must include the evidence block from the review rubric / PR template.

## Validation-script convention

Every behavioral change should ship with a runnable validation script or update
an existing one. Validation cost is the bottleneck; scripts make review and
post-merge verification cheap.

A validation script must, where possible:

- include at least one positive case showing the new or fixed behavior works;
- include at least one negative case showing bad input, the old failure, or a
  denied path is still rejected;
- print an unambiguous `PASS` or `FAIL` for each case;
- exit non-zero if any case fails;
- prefer fixture-based execution over live credentials or shared-state side
  effects;
- clearly document any live-credential or environment-dependent portions if
  they cannot be fixture-based.

Validators must not merge unwired: every `scripts/validate_*.py` is either
referenced in `.github/workflows/ci.yml` or carries a `manual-only:` reason in
its module docstring (for validators needing hardware, credentials, or a live
deployment). `validate_repo_hygiene` enforces this in CI — a new validator that
is neither wired nor annotated fails the build.

Existing example:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python scripts/validate_snapshot.py
```

## Development checks

Before opening a PR, run:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m compileall -q scripts
python -m compileall -q metewright
python scripts/validate_snapshot.py
python scripts/validate_observation.py
python scripts/validate_service_scaffold.py
python scripts/validate_collection_research.py
python scripts/validate_collector.py
python scripts/validate_antigravity.py
python scripts/validate_status_probes.py
python scripts/validate_monitor.py
python scripts/validate_codex.py
python scripts/validate_copilot.py
python scripts/validate_muse.py
python scripts/validate_security.py
python scripts/validate_api.py
python scripts/validate_prediction.py
python scripts/validate_capabilities.py
python scripts/validate_metrics.py
python scripts/validate_reset_times.py
python scripts/validate_mcp.py
python scripts/validate_allocation.py
python scripts/validate_dashboard.py
python scripts/validate_mvp_e2e.py
python scripts/validate_packaging.py
python scripts/validate_repo_hygiene.py
ruff check metewright scripts
ruff format --check metewright scripts
```

The same checks run in CI for pushes to `main` and pull requests.

## Security and privacy

Metewright is never a credential store. Probe and collector contributions must
emit sanitized metadata only. Raw provider output, error text, hostnames,
account labels, and logs should be treated as potentially sensitive until
explicitly redacted. The enforced baseline lives in
[docs/security-privacy-baseline.md](docs/security-privacy-baseline.md) and is
checked by `python scripts/validate_security.py`.
