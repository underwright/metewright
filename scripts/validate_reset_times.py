#!/usr/bin/env python3
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from metewright.probes import failure_observation  # noqa: E402
from metewright.reset_times import EXTRACTOR_VERSION, extract_reset_at  # noqa: E402
from metewright.validation import validate_observation  # noqa: E402


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def main():
    failures = 0
    corpus = json.loads((ROOT / "examples" / "reset-times" / "corpus.json").read_text(encoding="utf-8"))
    cases = corpus["cases"]
    failures += not report(
        "positive: corpus contains at least ten real-world message shapes",
        len(cases) >= 10,
        f"cases={len(cases)}",
    )

    mismatches = []
    provenance_errors = []
    for case in cases:
        extracted = extract_reset_at(case["text"], case["now"])
        if extracted is None:
            mismatches.append(f"{case['name']}: no extraction")
            continue
        if extracted["reset_at"] != case["expected_reset_at"]:
            mismatches.append(f"{case['name']}: {extracted['reset_at']} != {case['expected_reset_at']}")
        if extracted["confidence"] != case["expected_confidence"]:
            mismatches.append(f"{case['name']}: confidence {extracted['confidence']}")
        provenance = extracted.get("provenance", {})
        if (
            provenance.get("kind") != "inferred"
            or provenance.get("source") != EXTRACTOR_VERSION
            or provenance.get("detail") != "parsed-from-error:" + case["expected_pattern"]
        ):
            provenance_errors.append(case["name"])
        if case["text"] in json.dumps(extracted):
            provenance_errors.append(case["name"] + " echoes raw text")
    failures += not report(
        "positive: every corpus message extracts the expected reset time and confidence",
        not mismatches,
        "; ".join(mismatches[:4]),
    )
    failures += not report(
        "positive: parsed output is provenance-tagged without echoing raw provider text",
        not provenance_errors,
        "; ".join(provenance_errors[:4]),
    )

    negative_failures = []
    for case in corpus["negative_cases"]:
        if extract_reset_at(case["text"], case["now"]) is not None:
            negative_failures.append(case["name"])
    failures += not report(
        "negative: unparseable, vague, past, unrelated, or malformed input returns null rather than a guess",
        not negative_failures,
        "; ".join(negative_failures),
    )

    edge_ok = extract_reset_at(None) is None and extract_reset_at("", "2026-12-03T12:00:00Z") is None
    failures += not report("negative: empty and non-string input returns null", edge_ok)

    options = {"provider": "claude", "account": "work", "seat": "primary", "stale_seconds": 900}
    observation = failure_observation(
        options,
        "validation-probe",
        "quota_exhausted",
        "usage limit reached; resets in 2 hours",
    )
    extraction = observation["signal"]["facts"].get("reset_at_extraction", {})
    integration_ok = (
        observation["signal"]["facts"]["reset_at"] is not None
        and extraction.get("provenance", {}).get("source") == EXTRACTOR_VERSION
        and extraction.get("provenance", {}).get("kind") == "inferred"
        and not validate_observation(observation)
    )
    failures += not report(
        "positive: probe failure observations carry schema-valid extracted reset provenance",
        integration_ok,
        json.dumps(observation["signal"]["facts"]),
    )

    unparseable_observation = failure_observation(
        options,
        "validation-probe",
        "provider_error",
        "provider exploded without reset information",
    )
    unparseable_ok = (
        unparseable_observation["signal"]["facts"]["reset_at"] is None
        and "reset_at_extraction" not in unparseable_observation["signal"]["facts"]
        and not validate_observation(unparseable_observation)
    )
    failures += not report(
        "negative: unparseable failure text leaves reset_at explicitly null without invented provenance",
        unparseable_ok,
        json.dumps(unparseable_observation["signal"]["facts"]),
    )

    if failures:
        print(f"FAIL: {failures} reset-time validation case(s) failed")
        return 1
    print("PASS: all reset-time validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
