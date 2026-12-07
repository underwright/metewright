"""Observability bootstrap: Python logging + OpenTelemetry tracing.

Logging goes to stderr (CLI stdout stays JSON-clean) at INFO by default;
``MW_LOG_LEVEL`` or ``--verbose`` lower it.

Tracing uses the OpenTelemetry SDK. Spans are always created (cheap no-ops
without an exporter). Export happens when:

- ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set -> OTLP/HTTP protobuf exporter, or
- ``MW_OTEL_CONSOLE=1`` -> console exporter for local debugging.

Either way every span end is also logged at DEBUG via a logging processor,
so diagnostics exist even with no collector configured.
"""

import logging
import os
import sys

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanProcessor
from opentelemetry.trace import Status, StatusCode

_SERVICE_NAME = "metewright"
_logger = logging.getLogger("metewright")
_initialized = False


def configure_logging(level: str | None = None) -> None:
    """Idempotent stderr logging setup."""
    resolved = (level or os.environ.get("MW_LOG_LEVEL") or "INFO").upper()
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
        root.addHandler(handler)
    root.setLevel(resolved)
    if not logging.getLogger("metewright").handlers:
        pass  # module loggers propagate to root


class _LoggingSpanProcessor(SpanProcessor):
    """Mirror span completion into the log at DEBUG for collector-less diagnosis."""

    def on_end(self, span) -> None:  # noqa: D102 - interface method
        _logger.debug(
            "span %s ended status=%s attrs=%s",
            span.name,
            span.status.status_code.name,
            dict(span.attributes or {}),
        )


def init_telemetry() -> trace.Tracer:
    """Configure the global tracer provider once and return a tracer."""
    global _initialized
    if not _initialized:
        provider = TracerProvider(resource=Resource.create({"service.name": _SERVICE_NAME}))
        provider.add_span_processor(_LoggingSpanProcessor())
        otlp_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        if otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{otlp_endpoint}/v1/traces")))
            _logger.debug("OTLP span export to %s", otlp_endpoint)
        elif os.environ.get("MW_OTEL_CONSOLE") == "1":
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
            _logger.debug("console span export enabled")
        trace.set_tracer_provider(provider)
        _initialized = True
    return trace.get_tracer(_SERVICE_NAME)


def span_status(span, status: str, error_class: str | None) -> None:
    """Map a probe result status onto a span's OTel status."""
    if status == "ok":
        span.set_status(Status(StatusCode.OK))
    else:
        span.set_status(Status(StatusCode.ERROR, error_class or "error"))
