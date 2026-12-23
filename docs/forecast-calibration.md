# Forecast calibration (gh-190)

Burn-rate forecasts are only useful if consumers know how much to trust
them. Calibration backtests the forecast model against recorded quota
windows and publishes the measured error as a versioned artifact consumers
can query — so a degraded model is flagged, not silently trusted.

## Generating an artifact

```bash
metewright calibrate --out calibration.json          # backtests the journal
metewright calibrate --floor-mape 0.25 --out cal.json
```

The backtest replays each identity's recorded quota series: at every
recorded point past a warmup, it asks the model (currently
`deterministic-burn-rate/v1`) for a prediction using only evidence up to
that point, then scores predicted vs actual time-to-exhaustion. Points
whose window reset before exhaustion are censored, not scored. The same
journal slice reproduces the same artifact byte-for-byte
(`generated_at` aside).

## The artifact

`metewright.calibration.v1` (schema: `schemas/calibration.schema.json`):
MAPE and bias overall, per horizon (`next_reset`, `h24`, `window`), per
provider, and per opaque workload/stage label when recorded facts carry
them. It is pinned to the forecast `model` version that produced the
predictions — bumping the model marks prior calibration `stale_model`.
Records carry accuracy facts only: content-bearing or quality-judgment
fields are rejected by name.

## Querying and the quality floor

Configure an artifact and floor:

```json
{ "forecast": { "calibration_path": "calibration.json", "floor_mape": 0.35 } }
```

- `GET /v1/calibration` returns the artifact (404
  `calibration_unavailable` when unconfigured/missing, 500
  `calibration_invalid` when the file fails validation).
- `GET /v1/forecast` inference gains `advisory_only` + a `calibration`
  summary per seat: `calibrated` when the provider's MAPE is within the
  floor; `below_floor`, `stale_model`, `no_samples` and `unavailable` all
  set `advisory_only: true` and add an assumption naming the state.
  Unconfigured deployments keep the pre-gh-190 forecast shape exactly.

Consumers decide policy on `advisory_only` (dispatch anyway, shorten
leases, or wait for fresh evidence); Metewright only publishes the
measurement. Runnable proof: `python scripts/validate/forecast_calibration.py`.
