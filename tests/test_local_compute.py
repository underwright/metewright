"""local_compute capacity class (gh-157): derivation, schema, pick, probe."""

from __future__ import annotations

import json
import uuid

import pytest

from metewright.api import compute_exclusions, validate_pick_request
from metewright.derive import derive_state, local_compute_state, parse_time
from metewright.probes import LocalComputeProbe, read_meminfo
from metewright.validation import validate_observation

GIB = 1024**3
NOW = parse_time("2026-12-05T00:30:00Z")


def compute_obs(node="node-a", observed_at="2026-12-05T00:20:00Z", stale_after="2026-12-05T01:00:00Z", **facts):
    base = {"free_vram_bytes": 20 * GIB, "total_vram_bytes": 24 * GIB, "free_mem_bytes": None, "cpu_load": None}
    base.update(facts)
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-{uuid.uuid4()}",
        "idempotency_key": f"t/{uuid.uuid4().hex}",
        "identity": {
            "provider": "local-ollama",
            "account": node,
            "seat": "m",
            "observer": {"node": node, "harness": "x"},
        },
        "provenance": {"kind": "probe", "source": "local-compute-probe"},
        "observed_at": observed_at,
        "stale_after": stale_after,
        "signal": {"type": "local_compute", "unit": "bytes", "window": None, "facts": base},
    }


@pytest.mark.parametrize(
    ("facts", "state"),
    [
        ({"free_vram_bytes": 20 * GIB, "total_vram_bytes": 24 * GIB}, "available"),
        ({"free_vram_bytes": 4 * GIB, "total_vram_bytes": 24 * GIB}, "constrained"),
        ({"free_vram_bytes": 0, "total_vram_bytes": 24 * GIB}, "exhausted"),
        ({"free_vram_bytes": 10 * GIB, "min_free_vram_bytes": 12 * GIB}, "exhausted"),
        ({"free_vram_bytes": 20 * GIB, "total_vram_bytes": 24 * GIB, "gpu_util": 99}, "constrained"),
        ({"free_vram_bytes": None, "free_mem_bytes": None, "cpu_load": 1.0}, "unknown"),
        ({"free_vram_bytes": None, "free_mem_bytes": 30 * GIB, "total_mem_bytes": 64 * GIB}, "available"),
    ],
)
def test_local_compute_state(facts, state):
    assert local_compute_state(facts) == state


def test_derive_state_uses_fresh_compute_and_stale_is_unknown():
    assert derive_state([compute_obs()], NOW)["state"] == "available"
    stale = compute_obs(observed_at="2026-12-05T00:00:00Z", stale_after="2026-12-05T00:10:00Z")
    assert derive_state([stale], NOW)["state"] == "unknown"


def test_schema_accepts_and_rejects_local_compute():
    good = compute_obs()
    good["observed_at"], good["stale_after"] = "2026-12-05T00:20:00Z", "2026-12-05T01:00:00Z"
    assert validate_observation(good) == []
    bad = compute_obs()
    del bad["signal"]["facts"]["free_vram_bytes"]
    assert any("free_vram_bytes" in error for error in validate_observation(bad))
    negative = compute_obs(free_vram_bytes=-1)
    assert validate_observation(negative)


def test_pick_validation_compute_requirements():
    assert validate_pick_request({"requirements": {"min_vram_bytes": 8 * GIB, "min_mem_bytes": 1}}) == []
    assert validate_pick_request({"requirements": {"min_vram_bytes": 0}})
    assert validate_pick_request({"requirements": {"min_vram_bytes": True}})


def test_compute_exclusions_requirement_nodes_and_staleness():
    roomy = [compute_obs()]
    assert compute_exclusions(roomy, {"min_vram_bytes": 8 * GIB}, NOW)[0] == []
    assert compute_exclusions(roomy, {"min_vram_bytes": 21 * GIB}, NOW)[0] == ["free_vram_bytes_below_requirement"]
    assert compute_exclusions(roomy, {"min_vram_bytes": 8 * GIB}, NOW, {"node-b"})[0] == [
        "compute_signal_missing_or_stale"
    ]
    assert compute_exclusions(roomy, {"min_vram_bytes": 8 * GIB}, NOW, {"node-a"})[1]["node"] == "node-a"
    stale = [compute_obs(observed_at="2026-12-05T00:00:00Z", stale_after="2026-12-05T00:10:00Z")]
    assert compute_exclusions(stale, {"min_vram_bytes": 1}, NOW)[0] == ["compute_signal_missing_or_stale"]
    unknown = [compute_obs(free_vram_bytes=None)]
    assert compute_exclusions(unknown, {"min_vram_bytes": 1}, NOW)[0] == ["free_vram_bytes_unknown"]
    assert compute_exclusions(roomy, {}, NOW)[0] == []


def test_probe_recorded_and_meminfo(tmp_path):
    recorded = tmp_path / "c.json"
    recorded.write_text(json.dumps({"free_vram_bytes": 10 * GIB, "total_vram_bytes": 24 * GIB, "cpu_load": 0.5}))
    options = {"provider": "local-ollama", "seat": "m", "node": "n1", "local_compute_recorded_response": str(recorded)}
    result = LocalComputeProbe().collect(options)
    assert result.status == "ok"
    observation = result.observations[0]
    assert validate_observation(observation) == []
    assert observation["identity"]["observer"]["node"] == "n1"
    assert observation["signal"]["facts"]["free_mem_bytes"] is None
    assert LocalComputeProbe().discover({"node": None})["available"] is False

    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       1000 kB\nMemFree:  10 kB\nMemAvailable:    500 kB\n")
    assert read_meminfo(str(meminfo)) == {"free_mem_bytes": 500 * 1024, "total_mem_bytes": 1000 * 1024}


def test_probe_nvidia_smi_fake_binary(tmp_path):
    fake = tmp_path / "nvidia-smi"
    fake.write_text("#!/bin/sh\necho '1024, 2048, 40'\necho '512, 2048, 90'\n")
    fake.chmod(0o755)
    options = {
        "provider": "local",
        "seat": "m",
        "node": "n1",
        "nvidia_smi_bin": str(fake),
        "meminfo_path": "/nonexistent",
    }
    facts = LocalComputeProbe().collect(options).observations[0]["signal"]["facts"]
    assert facts["free_vram_bytes"] == 1536 * 1024 * 1024
    assert facts["total_vram_bytes"] == 4096 * 1024 * 1024
    assert facts["gpu_util"] == 90
    assert facts["gpu_count"] == 2
