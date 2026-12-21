# Local-compute capacity class (gh-157)

Fleets that run local models (Ollama, llama.cpp, vLLM) on fleet hardware treat
GPU/CPU headroom as allocatable capacity. Metewright treats it as a seat, the same
way it treats a subscription seat. The seat identity is still `provider/account/seat`
(convention: `provider=local-<runtime>`, `account=<node>`, `seat=<model>`), but the
seat is **bound to a node** and its capacity evidence is a `local_compute` signal
observed on that node.

## Signal

```json
{
  "type": "local_compute",
  "unit": "bytes",
  "window": null,
  "facts": {
    "free_vram_bytes": 21474836480,
    "total_vram_bytes": 25769803776,
    "gpu_util": 12,
    "cpu_load": 0.8,
    "free_mem_bytes": 34359738368,
    "total_mem_bytes": 68719476736,
    "min_free_vram_bytes": 8589934592,
    "reset_at": null
  }
}
```

- The schema requires `free_vram_bytes`, `free_mem_bytes`, and `cpu_load`, but each
  may be `null`. Null means "not measured" (cold-start honesty) and is never read as
  free capacity. `gpu_util` is a percent (0–100). `cpu_load` is the 1-minute load average.
- `min_free_*_bytes` (optional) is the declared footprint of the model the seat
  serves.
- The node is the observation's `identity.observer.node`.

## Derivation

Each measured resource (VRAM, then memory) derives one state:

| Condition | State |
| --- | --- |
| `free <= 0`, or `free < min_free_*` | `exhausted` |
| `free / total <= 0.2` | `constrained` |
| otherwise | `available` |
| no resource measured (all null) | `unknown` |

If `gpu_util >= 95`, the result is also marked `constrained`. The seat takes the most restrictive
state. A node that stops reporting goes past `stale_after`. Its signal is then dropped
from derivation, so the seat derives `unknown` (`freshness.stale = true`) and is never
assumed available.

Surfaces: `/v1/availability` returns the signal in `snapshot.signals`. Each `/v1/status`
seat has a `compute` entry (latest facts, provenance, `fresh`), or `null` for
non-local seats.

## Pick

`requirements.min_vram_bytes` and `requirements.min_mem_bytes` are positive integers.
A seat is eligible only when its **latest fresh** `local_compute` signal reports at
least that much free VRAM or memory. Exclusion reasons:

- `free_vram_bytes_below_requirement` / `free_mem_bytes_below_requirement`
- `free_vram_bytes_unknown` / `free_mem_bytes_unknown`: the fact was null
- `compute_signal_missing_or_stale`: no fresh signal (from a requested node)

These requirements combine with `constraints.nodes`. When nodes are given, only a signal
observed on one of those nodes counts. A seat with headroom on another node is
excluded with both `topology_node_not_attested` and
`compute_signal_missing_or_stale`. Candidates expose the facts used under
`facts.compute`.

## Probe

`local-compute-probe` (provider `local`, harness `local`) runs on the node. It reads:

- `nvidia-smi --query-gpu=memory.free,memory.total,utilization.gpu`: VRAM summed
  across GPUs, peak utilization;
- `/proc/meminfo` (`MemAvailable`/`MemTotal`);
- `os.getloadavg()`.

Anything it cannot read stays `null`. The seat must have a `node`, or discovery fails
(`misconfigured`). Options: `nvidia_smi_bin`, `meminfo_path`,
`min_free_vram_bytes`, `min_free_mem_bytes`, and `local_compute_recorded_response`
(alias `recorded_response`) for fixtures. Observations ship with `metewright ship`
like any other probe's. See `examples/config/agents/local-compute.json`.

Non-scope: launching or scheduling local inference (the orchestrator's job), and GPU
telemetry history beyond capacity decisions.

## Validation

```sh
python scripts/validate_local_compute.py                # ephemeral local server
python scripts/validate_local_compute.py --base URL     # deployed (METEWRIGHT_WRITE_TOKEN if auth is enforced)
```

The script prints PASS/FAIL per case and exits non-zero on any failure. Positive cases: a
seat with headroom is journaled, derived, and visible in status and availability; pick selects it,
including under `constraints.nodes`. Negative cases: below-requirement VRAM is
excluded, a stale node is `unknown` and excluded, an off-node seat is excluded, the
schema and pick inputs are rejected, and null facts are never treated as free.
