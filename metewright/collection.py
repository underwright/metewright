"""Configured collection cycle shared by the CLI, HTTP service, and MCP tools.

`metewright collect`, the monitor loop, `POST /v1/collect`, and the
`collect_now` MCP tool all run the same path: expand `config.json` seats
into probe tasks, run each probe's discover->collect, ingest the emitted
observations plus a collector-health record, and report per-task outcomes.
"""

import logging
import time

from metewright.alerts import emit_alerts, resolve_alerts, retry_pending_alerts
from metewright.config import normalize_probe_config
from metewright.derive import format_time, utc_now
from metewright.ingest import ingest_validated
from metewright.probes import PROBES, ProbeResult, base_observation, failure_observation, health_observation
from metewright.registry import AGENT_BY_PROBE
from metewright.security import redact_text
from metewright.service import disabled_seat_keys, quotas_document
from metewright.telemetry import init_telemetry, span_status

log = logging.getLogger(__name__)


def configured_collections(config: dict, store=None) -> list[dict]:
    """Probe tasks for every configured seat.

    When `store` is given, seats disabled in the seat registry (PUT/DELETE
    /v1/seats) are skipped so a dashboard disable actually stops collection.
    """
    disabled = disabled_seat_keys(store) if store is not None else set()
    tasks = []
    for seat in config.get("seats", []):
        if (seat["provider"], seat.get("account"), seat["seat"]) in disabled:
            continue
        for probe in seat.get("probes", []):
            options = {
                "provider": seat["provider"],
                "account": seat.get("account"),
                "seat": seat["seat"],
                "node": seat.get("node"),
                "harness": seat.get("harness"),
                "stale_seconds": probe.get("stale_seconds") or 900,
                "timeout": probe.get("timeout") or 10,
            }
            options.update(normalize_probe_config(probe))
            options.setdefault("node", seat.get("node"))
            options.setdefault("harness", seat.get("harness"))
            tasks.append(
                {"probe": probe["name"], "options": options, "seat": seat, "alerts": resolve_alerts(config, seat)}
            )
    return tasks


def _emit_alert_observation(store, options: dict, signal: dict, source: str) -> None:
    outcome = ingest_validated(store, base_observation(options, signal, "inferred", source))
    if not outcome["accepted"]:
        log.warning("alert_emit observation rejected: %s", outcome)


def run_collection_task(
    store, probe_name: str, options: dict, alerts: dict | None = None, method: str = "collect"
) -> dict:
    tracer = init_telemetry()
    probe_class = PROBES[probe_name]
    probe = probe_class()
    agent = AGENT_BY_PROBE.get(probe_name) or {}
    if not options.get("provider") or options.get("provider") == "unknown":
        options = {**options, "provider": agent.get("provider")}
    if not options.get("harness"):
        options = {**options, "harness": agent.get("harness")}
    with tracer.start_as_current_span("probe.collect") as span:
        span.set_attributes(
            {
                "probe.name": probe.name,
                "probe.method": method,
                "provider": str(options.get("provider") or ""),
                "account": str(options.get("account") or ""),
                "seat": str(options.get("seat") or ""),
                "node": str(options.get("node") or ""),
            }
        )
        try:
            discovery = probe.discover(options)
        except Exception as exc:
            span.record_exception(exc)
            log.exception("probe %s discover raised", probe.name)
            discovery = {"available": False, "detail": f"discover crashed: {exc}"}
        span.set_attribute("discovery.available", bool(discovery["available"]))
        log.info(
            "probe %s discovery available=%s detail=%s", probe.name, discovery["available"], discovery.get("detail")
        )
        if not discovery["available"]:
            log.warning("probe %s unavailable: %s", probe.name, discovery["detail"])
            result = ProbeResult(
                [failure_observation(options, probe.name, "misconfigured", discovery["detail"])],
                "error",
                "misconfigured",
                discovery["detail"],
                0,
            )
        else:
            try:
                result = probe.canary(options) if method == "canary" else probe.collect(options)
            except Exception as exc:
                span.record_exception(exc)
                log.exception("probe %s collect raised", probe.name)
                result = ProbeResult(
                    [failure_observation(options, probe.name, "unknown", str(exc))],
                    "error",
                    "unknown",
                    str(exc),
                    0,
                )
        span.set_attributes(
            {
                "probe.status": result.status,
                "probe.error_class": result.error_class or "",
                "observations.seen": len(result.observations),
            }
        )
        span_status(span, result.status, result.error_class)
        emitted_alerts = []
        if alerts is not None:
            emitted_alerts = emit_alerts(store, options, result.observations, alerts, _emit_alert_observation)
        if result.status != "ok":
            log.warning(
                "probe %s finished status=%s error_class=%s detail=%s",
                probe.name,
                result.status,
                result.error_class,
                redact_text(str(result.detail))[:200] if result.detail else "",
            )
        else:
            log.info("probe %s ok observations=%d method=%s", probe.name, len(result.observations), result.detail)
    outcomes = []
    rejected = 0
    try:
        for observation in [*result.observations, health_observation(options, probe, result)]:
            outcome = ingest_validated(store, observation)
            if not outcome["accepted"]:
                rejected += 1
                log.warning("ingest rejected observation for probe %s: %s", probe.name, outcome)
            outcomes.append(outcome)
    except Exception as exc:
        log.exception("probe %s post-collect ingest/health path raised", probe.name)
        outcomes.append({"accepted": False, "error": f"{type(exc).__name__}: {exc}"})
        rejected += 1
    if alerts is not None:
        still_pending = retry_pending_alerts(store, alerts)
        if still_pending:
            log.warning("probe %s: %d alert delivery(ies) still pending", probe.name, still_pending)
    if rejected:
        log.warning("probe %s: %d observation(s) rejected on ingest", probe.name, rejected)
    safe_discovery = dict(discovery)
    if safe_discovery.get("detail"):
        safe_discovery["detail"] = redact_text(str(safe_discovery["detail"]))
    return {
        "probe": probe.name,
        "probe_version": probe.version,
        "provider": options.get("provider"),
        "account": options.get("account"),
        "seat": options.get("seat"),
        "discovery": safe_discovery,
        "status": result.status,
        "error_class": result.error_class,
        "detail": redact_text(result.detail) if result.detail else result.detail,
        "observations_seen": len(result.observations),
        "ingest_outcomes": outcomes,
        "alerts": emitted_alerts,
    }


def collect_now(store, config: dict, probe_name: str | None = None) -> dict:
    """Run configured probe tasks now and return outcomes plus the refreshed quotas view.

    `probe_name` optionally narrows the cycle to one configured probe. Raises
    ValueError when the config has no tasks (or none match the filter), or when
    the named probe is not registered.
    """
    if probe_name is not None and probe_name not in PROBES:
        raise ValueError(f"unknown probe: {probe_name}")
    tasks = configured_collections(config, store)
    if probe_name is not None:
        tasks = [task for task in tasks if task["probe"] == probe_name]
    if not tasks:
        raise ValueError("no configured probes found in config")
    started = time.monotonic()
    with init_telemetry().start_as_current_span("collect.cycle") as span:
        span.set_attributes({"collect.tasks": len(tasks), "collect.probe_filter": probe_name or ""})
        collections = [run_collection_task(store, task["probe"], task["options"], task.get("alerts")) for task in tasks]
        errors = sum(1 for item in collections if item["status"] == "error")
        duration_ms = (time.monotonic() - started) * 1000
        span.set_attributes(
            {"collect.ok": len(collections) - errors, "collect.errors": errors, "collect.duration_ms": duration_ms}
        )
    log.info(
        "collect cycle complete: %d task(s), %d ok, %d error in %.0fms",
        len(collections),
        len(collections) - errors,
        errors,
        duration_ms,
    )
    forecasts_emitted = 0
    try:
        from metewright.forecast import emit_forecast_observations

        forecasts_emitted = emit_forecast_observations(store)
    except Exception as exc:  # noqa: BLE001 - forecast emit must not fail collection
        log.warning("forecast emission failed: %s", exc)
    return {
        "schema_version": "metewright.collect.v1",
        "generated_at": format_time(utc_now()),
        "collections": collections,
        "forecasts_emitted": forecasts_emitted,
        "quotas": quotas_document(store, config),
    }
