# Validation metrics harness

Metewright's success metrics are computed by `metewright/metrics.py` and exposed through the replayable CLI command:

```bash
metewright metrics --replay examples/metrics/valid-replay.json
metewright metrics --db /tmp/metewright.db
```

The replay input is `metewright.metrics-replay.v1`. It contains factual exports rather than live-service state:

- `observations`: journal observations, using the normal observation envelope.
- `decision_events`: exported API/pick decisions with `freshness` recorded as `fresh`, `stale`, or `unknown`.
- `forecast_evaluations`: exported forecast-review records pairing a predicted exhaustion/reset timestamp with observed reality. `censored` rows are excluded from accuracy because reality is not yet known.
- `allocation_events` and `consumption_reports`: lease/allocation exports accepted by the metrics harness. They are optional; allocation calibration stays unmeasurable until both are present.

The output is `metewright.metrics.v1`. Input counts are facts; percentages, rates, utilization, and calibration values are derived. Missing or insufficient evidence returns `status: unmeasurable` and `value: null` with a reason. It is never silently converted to zero.

## Current calculations

- **Forecast accuracy**: for uncensored forecast evaluations, correct observations are those whose absolute predicted/observed timestamp error is within `tolerance_seconds`; false alarms are incorrect. Results are grouped by low/medium/high confidence.
- **Decision freshness**: fresh exported API/pick decisions divided by all exported decisions, including stale and unknown decisions in the denominator.
- **Reset-window utilization**: for completed reset windows with numeric quota facts, the final pre-reset `used / limit`, averaged across completed windows.
- **Allocation calibration**: unmeasurable unless both allocation events and consumption reports are present. Once present, it reports allocation failure rate, avoided-failure rate, and mean consumption calibration error.

The positive and negative validation harness is:

```bash
python scripts/validate_metrics.py
```
