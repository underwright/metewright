## Summary

- What changed:
- Why:
- Issue/acceptance criteria:

## ADR / Design (DoR + DoD gate)

- ADRs followed/updated: <!-- link docs/adr/... or "N/A - reason" -->
- Layer: <!-- domain | application | infrastructure | mixed (explain) -->
- Interface/ABC impact: <!-- new/changed ABC or N/A -->
- Schema/config/API change: <!-- yes/no; migration/compat notes -->

## Validation / TDD (required)

- Positive case:
- Negative case:
- Command(s):
  - `python3 scripts/validate_...py`
- Result (PASS/FAIL summary):

## Coverage / Quality

- New/changed module coverage: <!-- >=85% or evidence -->
- Critical modules >=85% (store/derive/validation/security/ingest/probes mapping): <!-- yes/no/n-a -->
- `ruff` / compile / relevant validations:

## Security / Privacy

- No credentials/tokens/secret material stored, logged, or added to fixtures/docs: <!-- yes -->
- Redaction/sanitization impact: <!-- none or details -->

## Rollout / Post-deploy (if applicable)

- Deploy target / rollback:
- Post-deploy validation evidence (or reason not automatable + manual procedure):

## Reviewer checklist

- [ ] I reviewed against [`docs/pr-review-rubric.md`](../docs/pr-review-rubric.md) (DoR + DoD gates).
