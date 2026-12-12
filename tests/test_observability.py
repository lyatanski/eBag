import io
import json
import logging
import re
import socket
import urllib.request
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY
from prometheus_client.openmetrics.exposition import generate_latest as openmetrics_latest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app import db as db_module
from app.db import get_db
from app.main import create_app
from app.observability import logs, tracing
from app.observability.metrics import start_metrics_server

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"
TRACE_ID_FORMAT = re.compile(r"[0-9a-f]{32}")
DURATION_COUNT = "http_server_request_duration_seconds_count"


def _app(db: Session) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    return app


@pytest.fixture
def capture_logs() -> Callable[[], io.StringIO]:
    """Redirects the service's log handler (installed when an app is created) to a buffer."""

    def _capture() -> io.StringIO:
        handler = next(h for h in logging.getLogger().handlers if isinstance(h, logs._ServiceHandler))
        stream = io.StringIO()
        handler.setStream(stream)
        return stream

    return _capture


def _parse(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- Request ID ---------------------------------------------------------------------------


def test_every_response_has_a_generated_request_id(anon_client):
    first = anon_client.get("/api/v1/categories").headers["X-Request-ID"]
    second = anon_client.get("/api/v1/categories").headers["X-Request-ID"]
    assert TRACE_ID_FORMAT.fullmatch(first)
    assert TRACE_ID_FORMAT.fullmatch(second)
    assert first != second


def test_request_id_continues_incoming_trace(anon_client):
    response = anon_client.get("/api/v1/categories", headers={"traceparent": TRACEPARENT})
    assert response.headers["X-Request-ID"] == TRACE_ID


@pytest.mark.parametrize(
    "traceparent",
    ["garbage", f"00-{'0' * 32}-00f067aa0ba902b7-01", f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01"],
)
def test_invalid_traceparent_gets_a_new_id(anon_client, traceparent):
    request_id = anon_client.get("/api/v1/categories", headers={"traceparent": traceparent}).headers["X-Request-ID"]
    assert TRACE_ID_FORMAT.fullmatch(request_id)
    assert request_id != TRACE_ID


def test_client_supplied_request_id_is_ignored(anon_client):
    response = anon_client.get("/api/v1/categories", headers={"X-Request-ID": "made-up"})
    assert TRACE_ID_FORMAT.fullmatch(response.headers["X-Request-ID"])
    assert response.headers.get_list("X-Request-ID") == [response.headers["X-Request-ID"]]


# --- Logs ---------------------------------------------------------------------------------


def test_log_lines_are_json_with_the_request_id(anon_client, idp, capture_logs):
    stream = capture_logs()
    response = anon_client.post(
        "/api/v1/categories",
        json={"name": "Fruit"},
        headers={"Authorization": f"Bearer {idp.token(sub='user-1')}", "traceparent": TRACEPARENT},
    )
    assert response.status_code == 201
    records = _parse(stream)

    audit = next(r for r in records if r["logger"] == "app.audit")
    assert audit["trace_id"] == TRACE_ID
    assert audit["event"] == "write_authorized"
    assert audit["subject"] == "user-1"
    assert audit["level"] == "INFO"

    access = next(r for r in records if r["logger"] == "app.access")
    assert access == access | {
        "trace_id": TRACE_ID,
        "method": "POST",
        "path": "/api/v1/categories",
        "route": "/api/v1/categories",
        "status": 201,
        "message": f"POST /api/v1/categories 201 {access['duration_ms']:.1f}ms",
    }
    assert access["timestamp"].endswith("+00:00")


def test_probes_are_not_in_the_access_log(anon_client, capture_logs):
    stream = capture_logs()
    anon_client.get("/livez")
    assert not [r for r in _parse(stream) if r["logger"] == "app.access"]


def test_text_log_format(settings_env, db, capture_logs):
    settings_env(LOG_FORMAT="text")
    with TestClient(_app(db)) as client:
        stream = capture_logs()
        client.get("/api/v1/categories", headers={"traceparent": TRACEPARENT})
    assert f"INFO app.access [{TRACE_ID}] GET /api/v1/categories 200" in stream.getvalue()


def test_unhandled_error_is_a_json_500_with_request_id(db, capture_logs):
    app = _app(db)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaput")

    with TestClient(app) as client:
        stream = capture_logs()
        response = client.get("/boom", headers={"traceparent": TRACEPARENT})
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert response.headers["X-Request-ID"] == TRACE_ID
    error = next(r for r in _parse(stream) if r["level"] == "ERROR")
    assert error["trace_id"] == TRACE_ID
    assert "RuntimeError: kaput" in error["exception"]


# --- Metrics ------------------------------------------------------------------------------


def _count(**labels: str) -> float:
    return REGISTRY.get_sample_value(DURATION_COUNT, labels) or 0.0


def test_request_metrics_use_the_route_template(anon_client):
    labels = {"method": "GET", "route": "/api/v1/products/{product_id}", "status_code": "404"}
    before = _count(**labels)
    anon_client.get("/api/v1/products/12345")
    anon_client.get("/api/v1/products/67890")
    assert _count(**labels) == before + 2


def test_error_series_start_at_zero(anon_client):
    # Exported before any request fails, so the first errors show up in rate()/increase().
    for method, route in [("GET", "/api/v1/categories"), ("DELETE", "/api/v1/products/{product_id}")]:
        assert REGISTRY.get_sample_value(DURATION_COUNT, {"method": method, "route": route, "status_code": "500"}) is not None


def test_unknown_routes_and_methods_do_not_create_new_series(anon_client):
    unmatched = {"method": "GET", "route": "unmatched", "status_code": "404"}
    other = {"method": "_OTHER", "route": "/api/v1/categories", "status_code": "405"}
    before = (_count(**unmatched), _count(**other))
    anon_client.get("/no/such/path/123")
    anon_client.request("BREW", "/api/v1/categories")
    assert (_count(**unmatched), _count(**other)) == (before[0] + 1, before[1] + 1)


def test_database_pool_metrics(monkeypatch):
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=3)
    monkeypatch.setattr(db_module, "_engine", engine)
    try:
        with engine.connect():
            assert REGISTRY.get_sample_value("db_pool_connections", {"state": "in_use"}) == 1
        assert REGISTRY.get_sample_value("db_pool_connections", {"state": "in_use"}) == 0
        assert REGISTRY.get_sample_value("db_pool_connections", {"state": "idle"}) == 1
        assert REGISTRY.get_sample_value("db_pool_max_connections") == 5 + 10
    finally:
        engine.dispose()


def test_metrics_are_served_on_their_own_port(settings_env, anon_client, db):
    port = _free_port()
    settings_env(METRICS_PORT=str(port))
    with TestClient(_app(db)) as client:
        client.get("/api/v1/categories")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode()
        assert client.get("/metrics").status_code == 404  # not on the API port
    assert 'http_server_request_duration_seconds_bucket{le="0.3",method="GET",route="/api/v1/categories"' in body
    with pytest.raises(OSError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=1)


def test_metrics_port_in_use_fails_with_a_clear_message():
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        sock.listen()
        with pytest.raises(RuntimeError, match="WEB_CONCURRENCY=1"):
            start_metrics_server(sock.getsockname()[1])


# --- Tracing ------------------------------------------------------------------------------


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    # Not monkeypatch: the settings fixture clears this function's cache after monkeypatch
    # would have restored it.
    original = tracing.get_tracer_provider
    tracing.get_tracer_provider = lambda: provider
    yield exporter
    tracing.get_tracer_provider = original
    provider.shutdown()


def _server_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def test_tracing_is_off_without_an_endpoint(settings_env):
    assert tracing.get_tracer_provider() is None
    assert tracing.telemetry_config()["tracing"] is False
    settings_env(OTEL_EXPORTER_OTLP_ENDPOINT="http://collector:4318", OTEL_SDK_DISABLED="true")
    assert not tracing.tracing_enabled()
    settings_env(OTEL_SDK_DISABLED=None)
    assert tracing.tracing_enabled()


def test_request_id_is_the_trace_id_of_the_request_span(spans, db, capture_logs):
    with TestClient(_app(db)) as client:
        stream = capture_logs()
        response = client.get("/api/v1/categories", headers={"traceparent": TRACEPARENT})
        client.get("/livez")

    [span] = _server_spans(spans)  # the probe is not traced
    assert span.name == "GET /api/v1/categories"
    assert f"{span.context.trace_id:032x}" == TRACE_ID == response.headers["X-Request-ID"]
    access = next(r for r in _parse(stream) if r["logger"] == "app.access")
    assert access["trace_id"] == TRACE_ID
    assert access["span_id"] == f"{span.context.span_id:016x}"


def test_latency_observations_link_to_their_trace(spans, db):
    with TestClient(_app(db)) as client:
        client.get("/api/v1/categories", headers={"traceparent": TRACEPARENT})
    exposition = openmetrics_latest(REGISTRY).decode()
    assert re.search(
        r'http_server_request_duration_seconds_bucket\{le="[^"]+",method="GET",route="/api/v1/categories",'
        rf'status_code="200"\}} \d+\.\d+ # \{{trace_id="{TRACE_ID}"\}}',
        exposition,
    )


def test_no_exemplar_without_tracing(anon_client):
    # The registry is shared by all tests, so look only at this route's series.
    anon_client.get("/api/v1/categories/1", headers={"traceparent": TRACEPARENT})
    lines = [
        line
        for line in openmetrics_latest(REGISTRY).decode().splitlines()
        if 'route="/api/v1/categories/{category_id}"' in line
    ]
    assert lines
    assert not [line for line in lines if "trace_id" in line]


def test_new_trace_when_no_traceparent(spans, db):
    with TestClient(_app(db)) as client:
        response = client.get("/api/v1/categories")
    [span] = _server_spans(spans)
    assert span.parent is None
    assert f"{span.context.trace_id:032x}" == response.headers["X-Request-ID"]


def test_unhandled_error_is_recorded_on_the_span(spans, db):
    app = _app(db)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaput")

    with TestClient(app) as client:
        assert client.get("/boom").status_code == 500
    [span] = _server_spans(spans)
    assert not span.status.is_ok
    assert [e.attributes["exception.type"] for e in span.events if e.name == "exception"] == ["RuntimeError"]


def test_sql_statements_are_traced(spans):
    engine = create_engine("sqlite://")
    tracing.instrument_engine(engine)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    finally:
        SQLAlchemyInstrumentor().uninstrument()
        engine.dispose()
    statements = {s.name: s.attributes.get("db.statement") for s in spans.get_finished_spans()}
    assert statements == {"connect": None, "SELECT": "SELECT 1"}
