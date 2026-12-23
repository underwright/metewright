import html
from datetime import timezone
from pathlib import Path

from metewright.api import forecast_document
from metewright.service import status_document


def identity_key(identity):
    return identity["provider"], identity.get("account"), identity["seat"]


def identity_label(identity):
    account = identity.get("account") or "no-account"
    return f"{identity['provider']} / {account} / {identity['seat']}"


def dashboard_rows(store, config, now):
    status = status_document(store, config)
    forecast = forecast_document(store, config, 24 * 3600, now)
    forecasts = {identity_key(item["identity"]): item for item in forecast["seats"]}
    rows = []
    for seat in status["seats"]:
        key = identity_key(seat["identity"])
        seat_forecast = forecasts.get(key, {})
        inference = seat_forecast.get("inference", {})
        usage = seat_forecast.get("facts", {}).get("usage") or {}
        rows.append(
            {
                "identity": seat["identity"],
                "label": identity_label(seat["identity"]),
                "state": seat["state"],
                "disabled": seat.get("disabled", False),
                "reset_at": seat["reset_at"],
                "windows": seat.get("windows", []),
                "credits": seat.get("credits", []),
                "provenance": seat["provenance"]
                if seat.get("disabled")
                else (seat.get("latest_provenance") or seat["provenance"]),
                "freshness": seat["freshness"],
                "latest_observed_at": seat["latest_observed_at"],
                "observation_count": seat["observation_count"],
                "burn_rate_per_hour": inference.get("burn_rate_per_hour"),
                "projected_exhausted_at": inference.get("projected_exhausted_at"),
                "confidence": inference.get("confidence", "low"),
                "usage": usage,
            }
        )
    return rows


def _text(value):
    return html.escape("—" if value is None else str(value), quote=True)


def _local_time(value, fallback):
    if not value:
        return html.escape(fallback)
    escaped = html.escape(str(value), quote=True)
    return f'<span data-iso="{escaped}">{escaped}</span>'


def _countdown(reset_at, now):
    if not reset_at:
        return "unknown"
    try:
        reset_time = reset_at.replace("Z", "+00:00")
        from datetime import datetime

        seconds = int((datetime.fromisoformat(reset_time).astimezone(timezone.utc) - now).total_seconds())
    except (TypeError, ValueError):
        return "unknown"
    if seconds <= 0:
        return "passed"
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def render_row(row, now):
    identity = row["identity"]
    provenance = row["provenance"]
    freshness = row["freshness"]
    state = row["state"]
    stale = freshness.get("stale")
    reset_at = row["reset_at"]
    usage = row["usage"] or {}
    burn = row["burn_rate_per_hour"]
    burn_text = "unknown" if burn is None else f"{burn:g}/h"
    projected = _local_time(row["projected_exhausted_at"], "no projection")
    last = _local_time(row["latest_observed_at"], "never")
    stale_text = "stale" if stale else "fresh"
    evidence = freshness.get("evidence_count", 0)
    provider = html.escape(str(identity["provider"]), quote=True)
    account = html.escape(str(identity.get("account") or ""), quote=True)
    seat = html.escape(str(identity["seat"]), quote=True)
    state_html = html.escape(state, quote=True)
    row_class = "is-stale" if stale else "is-fresh"
    provenance_kind = html.escape(str(provenance.get("kind", "unknown")))
    provenance_source = html.escape(str(provenance.get("source", "unknown")))
    quota_unit = html.escape(str(usage.get("unit") or "no quota unit"))
    account_label = _text(identity.get("account"))
    seat_href = f"#/seat/{provider}/{seat}" + (f"?account={account}" if account else "")
    windows = row.get("windows") or [{"window_label": "reset", "reset_at": reset_at}]
    window_cells = ""
    for window in windows[:4]:
        window_reset = html.escape(str(window.get("reset_at") or ""), quote=True)
        used = window.get("used")
        limit = window.get("limit")
        pct = f"{round(100 * used / limit)}% " if used is not None and limit else ""
        window_cells += (
            f'<div><span class="muted">{html.escape(str(window.get("window_label") or "reset"))} '
            f"{html.escape(pct)}</span>"
            f'<span data-countdown="{window_reset}">{html.escape(_countdown(window.get("reset_at"), now))}</span></div>'
        )
    for credit in (row.get("credits") or [])[:2]:
        expiry = html.escape(str(credit.get("expires_at") or ""), quote=True)
        pool = html.escape(str(credit.get("pool") or "credits"))
        window_cells += (
            f'<div><span class="muted">credit {pool} expires </span>'
            f'<span data-countdown="{expiry}">{html.escape(_countdown(credit.get("expires_at"), now))}</span></div>'
        )
    if row.get("disabled"):
        controls_lines = ['    <span class="muted">registry-disabled — open seat detail to re-enable</span>']
    else:
        controls_lines = [
            f'    <input class="reset-input" type="datetime-local" aria-label="reset time for {provider} {seat}">',
            '    <button type="button" class="attest" data-state="available">Available</button>',
            '    <button type="button" class="attest" data-state="exhausted">Exhausted</button>',
            '    <button type="button" class="attest danger" data-state="disabled">Disable</button>',
        ]
    lines = [
        f'<tr class="seat-row state-{state_html} {row_class}">',
        f'  <td><a href="{seat_href}"><strong>{provider}</strong></a>'
        f'<span class="muted"> / {account_label} / </span>{seat}</td>',
        f'  <td><span class="pill state-{state_html}">{html.escape(state)}</span>'
        f'<span class="freshness">{stale_text}</span></td>',
        f"  <td>{window_cells}</td>",
        f'  <td><span class="badge">{provenance_kind}</span><div class="muted">{provenance_source}</div></td>',
        f'  <td><span title="inference">{burn_text}</span>'
        f'<div class="muted inference">inference ({html.escape(row["confidence"])} confidence): '
        f"{projected}</div></td>",
        f'  <td>{last}<div class="muted">{evidence} signal(s), {quota_unit}</div></td>',
        f'  <td class="controls" data-provider="{provider}" data-account="{account}" data-seat="{seat}">',
        *controls_lines,
        "  </td>",
        "</tr>",
    ]
    return "\n".join(lines)


def dashboard_template():
    try:
        from importlib.resources import files

        return files("metewright").joinpath("dashboard.html").read_text(encoding="utf-8")
    except FileNotFoundError:
        return (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")


def render_dashboard(store, config, now, include_data=True):
    rows = dashboard_rows(store, config, now) if include_data else []
    rendered_rows = "\n".join(render_row(row, now) for row in rows)
    auth_notice = ""
    if not include_data:
        auth_notice = (
            '<div class="notice">Fleet data is not embedded when service authentication is configured. '
            "Enter a read or write bearer token, then refresh.</div>"
        )
    generated = html.escape(now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
    return (
        dashboard_template()
        .replace("__ROWS__", rendered_rows)
        .replace("__GENERATED__", generated)
        .replace("__AUTH_NOTICE__", auth_notice)
    )
