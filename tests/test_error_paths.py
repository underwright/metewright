"""Probe-boundary contract tests (gh-72): run_collection_task must never raise.

Every registered probe must produce a classified result dict for missing,
empty, or garbage options -- an exception is a bug, not an outcome.
"""

import pytest

from metewright.collection import run_collection_task
from metewright.probes import PROBES
from metewright.store import ObservationStore

PROBE_NAMES = sorted(PROBES)

IDENTITY = {"provider": "p", "account": "a", "seat": "s", "timeout": 5}

GARBAGE_OPTIONS = [
    # every option the CLI layer inserts as None when the flag is absent
    {
        k: None
        for k in (
            "agy_bin",
            "agy_recorded_response",
            "claude_config_dir",
            "claude_recorded_response",
            "claude_usage_url",
            "codex_bin",
            "codex_home",
            "codex_recorded_response",
            "copilot_token_env",
            "copilot_user_url",
            "copilot_recorded_response",
            "muse_bin",
            "muse_recorded_response",
            "probe_bin",
            "probe_recorded_response",
            "fixture_file",
            "timeout",
            "stale_seconds",
        )
    },
    # wrong types: numbers where strings/paths are expected, strings where
    # numbers are expected
    {
        "timeout": "not-a-float",
        "stale_seconds": {"bad": 1},
        "probe_bin": 12345,
        "claude_config_dir": object(),
        "muse_bin": True,
    },
    # empty dict -- every option entirely absent
    {},
]


@pytest.fixture(name="store")
def store_fixture(tmp_path):
    s = ObservationStore(str(tmp_path / "test.db"))
    yield s
    s.close()


@pytest.mark.parametrize("probe_name", PROBE_NAMES)
def test_empty_options_boundary_returns_dict(store, probe_name):
    result = run_collection_task(store, probe_name, {})
    assert isinstance(result, dict)
    assert result["status"] in {"ok", "error"}
    assert result["probe"] == probe_name


@pytest.mark.parametrize("options", GARBAGE_OPTIONS[:2], ids=["all-None", "wrong-types"])
@pytest.mark.parametrize("probe_name", PROBE_NAMES)
def test_garbage_options_boundary_never_raises(store, probe_name, options):
    result = run_collection_task(store, probe_name, {**IDENTITY, **options})
    assert isinstance(result, dict)
    assert result["status"] in {"ok", "error"}
    assert result["probe"] == probe_name


@pytest.mark.parametrize("probe_name", PROBE_NAMES)
def test_result_carries_classified_error_on_failure(store, probe_name):
    # All-None options must yield either a working result or an outcome with a
    # classified error_class -- never an unclassified raw exception bubbling up.
    result = run_collection_task(
        store,
        probe_name,
        {
            **IDENTITY,
            **GARBAGE_OPTIONS[0],
        },
    )
    if result["status"] == "error":
        assert result.get("error_class"), f"{probe_name} error outcome lacks error_class"
