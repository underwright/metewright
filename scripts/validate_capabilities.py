#!/usr/bin/env python3
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from metewright.api import pick_document  # noqa: E402
from metewright.config import load_config  # noqa: E402
from metewright.store import ObservationStore  # noqa: E402


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def main():
    failures = 0
    config = load_config(str(ROOT / "examples" / "config" / "basic.json"))
    inherited = config["seats"][0].get("capabilities", {})
    failures += not report(
        "positive: Claude model family inherits data-driven static capabilities",
        inherited == {"context_tokens": 200000, "model_tier": "heavy", "features": ["tools", "vision"]},
        str(inherited),
    )
    matrix = config["capability_matrix"]
    failures += not report(
        "positive: capability matrix covers Claude and Codex families",
        {"sonnet", "opus"} <= set(matrix.get("claude", {})) and "gpt" in matrix.get("codex", {}),
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.json"
        config = json.loads(json.dumps(config))
        config["seats"].append({"provider": "codex", "account": "work", "seat": "codex-main", "model_family": "gpt"})
        path.write_text(json.dumps(config))
        config = load_config(str(path))
        result = pick_document(
            ObservationStore(":memory:"),
            config,
            {"requirements": {"min_context_tokens": 100000, "model_tier": "heavy", "features": ["tools"]}},
            datetime.now(timezone.utc),
        )
        candidates = {item["identity"]["seat"] for item in result["candidates"]}
        excluded = {item["identity"]["seat"]: item["reasons"] for item in result["excluded"]}
        failures += not report(
            "positive: /v1/pick fit filtering uses inherited matrix capabilities",
            "primary" in candidates and "model_tier_below_requirement" in excluded.get("codex-main", []),
            str(result),
        )
        bad = json.loads(json.dumps(config))
        bad["capability_matrix"]["claude"]["sonnet"]["model_tier"] = "enormous"
        path.write_text(json.dumps(bad))
        try:
            load_config(str(path))
            invalid_ok = False
            detail = "accepted invalid tier"
        except ValueError as exc:
            invalid_ok = "model_tier must be" in str(exc)
            detail = str(exc)
        failures += not report("negative: invalid matrix capability fails fast", invalid_ok, detail)
    if failures:
        print(f"FAIL: {failures} capability validation case(s) failed")
        return 1
    print("PASS: all capability validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
