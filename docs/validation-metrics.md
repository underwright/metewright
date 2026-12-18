# Validation metrics harness

Metewright's success metrics are computed by `metewright/metrics.py` and exposed through the replayable CLI command:

```bash
metewright metrics --replay examples/metrics/valid-replay.json
metewright metrics --db /tmp/metewright.db
```

The replay input is `metewright.metrics-replay.v1`:

- `observations`: journal observations, using the normal observation envelope.
- `decision_events`: served API/pick decisions with `freshness` recorded as `fresh`, `stale`, or `unknown`.
- `forecast_evaluations`: forecast-review records pairing a predicted exhaustion/reset timestamp with observed reality. `censored` rows are excluded from accuracy because reality is not yet known.
- `allocation_events` and `consumption_reports`: lease/allocation records accepted by the metrics harness. They are optional; allocation calibration stays unmeasurable until both are present.

The output is `metewright.metrics.v1`. Input counts are facts; percentages, rates, utilization, and calibration values are derived. Missing or insufficient evidence returns `status: unmeasurable` and `value: null` with a reason. It is never silently converted to zero.

## Live pipeline (gh-159)

`--replay` accepts an export fixture; `--db` and `GET /v1/metrics` build the same
document from the live store, so every metric the evidence supports is computable
without manual exports:

- **Decision events are journaled by the service.** Each `GET /v1/status`,
  `GET /v1/availability`, `GET /v1/forecast`, and `POST /v1/pick` response appends a
  `decision_events` row: endpoint, timestamp, and the worst freshness verdict across
  the evidence-bearing seats the answer relied on (fresh / stale / unknown, plus
  counts in `detail`). Metadata only — no request bodies or user content. Journaling
  is fail-safe and never blocks or fails a response. CLI and MCP paths do not emit
  decision events; the metric measures *served HTTP decisions*.
- **Forecast predictions are journaled on change.** After every collect cycle
  (`monitor`, `collect`, `POST /v1/collect`), each seat+window's deterministic
  forecast is recomputed and journaled as a `quota_forecast` observation only when
  the prediction materially changed (status, `reset_at`, or
  `projected_exhaustion_at` moved beyond a 10-minute bucket). `metewright forecast
  --emit` still journals unconditionally. Forecasts carry a deterministic
  `confidence` tier from evidence depth (≥10 window points → high, ≥4 → medium,
  else low).
- **Evaluations are computed on read.** `evaluate_forecasts` pairs each journaled
  `quota_forecast` carrying `projected_exhaustion_at` with the first later capacity
  observation for the same seat+window that derives `exhausted` (`quota_usage`
  used≥limit, `seat_state`/`failure_observation` exhaustion). Outcome: `observed`
  (with `observed_at`), `false_alarm` when predicted_at + `tolerance_seconds`
  (1h default) passed with no exhaustion, or `censored` while unknowable.
- **Allocations and consumption reports** come straight from the leases and
  consumption tables — calibration becomes measurable as soon as a consumer
  reports consumption against a real `allocation_id`.

## Current calculations

- **Forecast accuracy**: for uncensored forecast evaluations, correct observations are those whose absolute predicted/observed timestamp error is within `tolerance_seconds`; false alarms are incorrect. Results are grouped by low/medium/high confidence.
- **Decision freshness**: fresh exported API/pick decisions divided by all exported decisions, including stale and unknown decisions in the denominator.
- **Reset-window utilization**: for completed reset windows with numeric quota facts, the final pre-reset `used / limit`, averaged across completed windows.
- **Allocation calibration**: unmeasurable unless both allocation events and consumption reports are present. Once present, it reports allocation failure rate, avoided-failure rate, and mean consumption calibration error.

The positive and negative validation harnesses are:

```bash
python scripts/validate_metrics.py           # replay math + contract
python scripts/validate_metrics_pipeline.py  # live store -> replay -> metrics (gh-159)
```
