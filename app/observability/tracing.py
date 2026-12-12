"""OpenTelemetry tracing, exported over OTLP (HTTP/protobuf).

Off unless an OTLP endpoint is configured, so there is no overhead without a collector. All
settings are the standard OpenTelemetry environment variables:

* ``OTEL_EXPORTER_OTLP_ENDPOINT`` (or ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``) turns it on,
* ``OTEL_SDK_DISABLED=true`` turns it off again,
* ``OTEL_SERVICE_NAME`` (default ``ebag-catalog``), ``OTEL_RESOURCE_ATTRIBUTES``,
  ``OTEL_TRACES_SAMPLER`` / ``OTEL_TRACES_SAMPLER_ARG``, ``OTEL_EXPORTER_OTLP_HEADERS``, etc.

Traced: every HTTP request except the probes (by FastAPI's built-in OpenTelemetry support,
including spans for dependencies, the endpoint and serialization), and every SQL statement of
the request pool.
"""

import os
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

from fastapi.telemetry import TelemetryConfig
from sqlalchemy import Engine
from starlette.types import Scope

from app.observability import PROBE_PATHS

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider

DEFAULT_SERVICE_NAME = "ebag-catalog"


def tracing_enabled() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


@lru_cache
def get_tracer_provider() -> "TracerProvider | None":
    """The process's tracer provider, or None when tracing is off."""
    if not tracing_enabled():
        return None
    # Imported here so the SDK and exporter are not even loaded when tracing is off.
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    try:
        service_version = version("ebag-catalog")
    except PackageNotFoundError:
        service_version = "unknown"
    resource = Resource.create({SERVICE_VERSION: service_version})
    # Without OTEL_SERVICE_NAME the SDK names the service "unknown_service:<executable>".
    if str(resource.attributes.get(SERVICE_NAME, "")).startswith("unknown_service"):
        resource = resource.merge(Resource({SERVICE_NAME: DEFAULT_SERVICE_NAME}))

    provider = TracerProvider(resource=resource)  # sampler from OTEL_TRACES_SAMPLER
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return provider


def telemetry_config() -> TelemetryConfig:
    """Settings for ``FastAPI(telemetry=...)``: request spans when tracing is on, else nothing.

    FastAPI's request metrics and log records stay off: metrics come from Prometheus and logs
    from the logging module.
    """
    provider = get_tracer_provider()
    return {
        "tracing": provider is not None,
        "tracer_provider": provider,
        "metrics": False,
        "logs": False,
        "auto_configure": False,
        "exclude": _excluded,
    }


def _excluded(scope: Scope) -> bool:
    return scope.get("path") in PROBE_PATHS


def instrument_engine(engine: Engine) -> None:
    provider = get_tracer_provider()
    if provider is None:
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().instrument(engine=engine, tracer_provider=provider)
