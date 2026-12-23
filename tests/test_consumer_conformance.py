from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from metewright.conformance import (
    CLAUSES,
    CLAUSES_REVISION,
    CONTRACT_ID,
    FakeMeteWright,
    load_factory,
    main,
    run_kit,
)

ROOT = Path(__file__).resolve().parents[1]
CONSUMERS = ROOT / "examples" / "consumers"
REFERENCE = f"{CONSUMERS / 'conformance_reference.py'}:ReferenceConsumer"

sys.path.insert(0, str(CONSUMERS))
from conformance_mutants import MUTANT_CLAIMS  # noqa: E402


def _post(url: str, body: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_reference_adapter_passes_every_clause():
    report = run_kit(load_factory(REFERENCE))
    assert report["verdict"] == "PASS", [item for item in report["clauses"] if item["verdict"] != "PASS"]
    assert report["passed"] == len(CLAUSES)
    assert report["contract"] == CONTRACT_ID
    assert report["clauses_revision"] == CLAUSES_REVISION


@pytest.mark.parametrize("mutant,clause", sorted(MUTANT_CLAIMS.items()))
def test_mutant_fails_the_clause_it_violates(mutant, clause):
    report = run_kit(load_factory(f"{CONSUMERS / 'conformance_mutants.py'}:{mutant}"), clauses=[clause])
    assert report["clauses"][0]["verdict"] == "FAIL", report["clauses"][0]["detail"]


def test_fake_refuses_quality_fields_and_unknown_allocations():
    fake = FakeMeteWright()
    base = fake.start()
    try:
        fake.add_seat("claude", seat="primary", account="work")
        status, lease = _post(
            f"{base}/v1/pick",
            {"estimated_cost": {"unit": "requests", "amount": 1}, "lease": {"ttl_seconds": 60}},
        )
        assert status == 200 and lease["lease"]["status"] == "active"
        aid = lease["lease"]["allocation_id"]

        status, body = _post(
            f"{base}/v1/allocations/{aid}/fit", {"orchestrator": "x", "outcome": "success", "score": 1}
        )
        assert status == 422, body
        status, body = _post(f"{base}/v1/allocations/alloc-9999/release", {})
        assert status == 404, body
    finally:
        fake.stop()


def test_unknown_clause_is_rejected():
    with pytest.raises(ValueError, match="unknown clause"):
        run_kit(load_factory(REFERENCE), clauses=["not.a-clause"])


def test_cli_reports_versioned_json_and_exit_codes(capsys):
    assert main(["--consumer", REFERENCE, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "PASS"
    assert report["contract"] == CONTRACT_ID
    assert report["clauses_revision"] == CLAUSES_REVISION

    mutant = f"{CONSUMERS / 'conformance_mutants.py'}:StaleAcceptingConsumer"
    assert main(["--consumer", mutant, "--clause", "staleness.stale-evidence-refused"]) == 1
    text = capsys.readouterr().out
    assert "FAIL staleness.stale-evidence-refused" in text
    assert f"contract {CONTRACT_ID}; clauses_revision {CLAUSES_REVISION}" in text


def test_cli_rejects_a_malformed_consumer_spec():
    with pytest.raises(SystemExit) as exit_info:
        main(["--consumer", "no-colon-here"])
    assert exit_info.value.code == 2
