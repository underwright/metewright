# Competitor spike fixture and comparison harness (gh-metewright-199)

Reproducible inputs for the build-vs-adopt decision in [ADR 0003](../../docs/adr/0003-build-adopt-competitor-spike.md) and the [comparison matrix](../../docs/competitive-spike/comparison-matrix.md).

- `factory-5x7.json`: synthetic five-person factory (five members, seven entitlements each). No credentials, no real accounts.
- `rival-evidence/<rival>.json`: per-rival scenario cells (status, evidence sentence, file:line citations) and the commands run. Each file is pinned to one commit; the validator rejects a drifted pin.
- `rival-evidence/logs/`: captured output for the rival commands recorded in those files.

## Run the validator

From the repository root, with the dev requirements installed (`python -m pip install -r requirements-dev.txt`):

```bash
python scripts/validate_competitor_spike.py
```

It replays the fixture through Metewright's own code, checks each scenario invariant, checks the rival evidence and pins, checks that the committed matrix matches regeneration, and checks the ADR. It prints one PASS or FAIL line per case and exits non-zero on any failure. It is offline and needs no provider credentials.

To regenerate the matrix after changing evidence:

```bash
python scripts/validate_competitor_spike.py --write-matrix
```

Do not edit `docs/competitive-spike/comparison-matrix.md` by hand; the validator fails if it differs from regeneration.

## Re-record rival evidence

Rival evidence is not re-recorded by the validator. To re-record one rival:

1. Clone it and check out the pinned commit from `RIVALS` in `scripts/validate_competitor_spike.py`.
   - Team AI Quota: Node.js 22+ (`npm test`).
   - AgentCompass-Router: Python 3.11+, installed with `uv` from the git URL.
   - open-agent-router: Python 3.14+ (`pytest` in the checkout).
2. Run the commands listed under `commands` in the rival's JSON, with `HOME` and state directories in a temp dir and no provider credentials.
3. Update the scenario cells with file:line citations that you have checked against the pinned checkout, and save the output under `rival-evidence/logs/`.
4. Run the validator. A cell that claims a numeric score, or a fabricated zero for a scenario the rival cannot represent, is rejected.
