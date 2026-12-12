import logging
import secrets
import time

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability import PROBE_PATHS
from app.observability.logs import trace_id_var
from app.observability.metrics import ACTIVE_REQUESTS, REQUEST_DURATION

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("app.access")

REQUEST_ID_HEADER = b"x-request-id"
# Anything else is reported as "_OTHER", so clients cannot create metric series at will.
_KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})
_propagator = TraceContextTextMapPropagator()


def request_trace_id(scope: Scope) -> str:
    """The request's single ID: a W3C trace ID (32 lowercase hex digits).

    With tracing on it is the active span's trace ID, which already continues an incoming
    ``traceparent``. Otherwise it is read from ``traceparent`` directly, or generated, so
    the ID means the same whether tracing is on or not.
    """
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        header = next((v for k, v in scope["headers"] if k == b"traceparent"), None)
        if header is not None:
            carrier = {"traceparent": header.decode("latin-1")}
            context = trace.get_current_span(_propagator.extract(carrier)).get_span_context()
    if context.is_valid:
        return trace.format_trace_id(context.trace_id)
    return secrets.token_hex(16)


class RequestTelemetryMiddleware:
    """Per request: the trace ID (in logs and ``X-Request-ID``), an access log line and metrics.

    It also turns unhandled exceptions into a JSON 500 that still carries ``X-Request-ID``,
    logged once with the traceback, instead of Starlette's plain-text 500.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        trace_id = request_trace_id(scope)
        token = trace_id_var.set(trace_id)
        request_id_header = (REQUEST_ID_HEADER, trace_id.encode())
        status_code = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                message = {**message, "headers": [*message.get("headers", []), request_id_header]}
            await send(message)

        start = time.perf_counter()
        ACTIVE_REQUESTS.inc()
        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            status_code = 500
            logger.exception("Unhandled error in %s %s", scope["method"], scope["path"])
            span = trace.get_current_span()
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}"))
            if response_started:
                raise  # too late to send a response; let the server close the connection
            response = JSONResponse({"detail": "Internal Server Error"}, status_code=500)
            await response(scope, receive, send_with_request_id)
        finally:
            duration = time.perf_counter() - start
            ACTIVE_REQUESTS.dec()
            self._record(scope, status_code, duration)
            trace_id_var.reset(token)

    @staticmethod
    def _record(scope: Scope, status_code: int, duration: float) -> None:
        method = scope["method"] if scope["method"] in _KNOWN_METHODS else "_OTHER"
        # The router stores the matched route in the scope: its path is the template
        # (/api/v1/products/{product_id}), which keeps the number of series bounded.
        route = getattr(scope.get("route"), "path", None) or "unmatched"
        # An exemplar links this observation to the request's trace, if it was recorded.
        span = trace.get_current_span().get_span_context()
        exemplar = {"trace_id": trace.format_trace_id(span.trace_id)} if span.trace_flags.sampled else None
        REQUEST_DURATION.labels(method, route, str(status_code)).observe(duration, exemplar)

        path = scope["path"]
        client = scope.get("client")
        duration_ms = round(duration * 1000, 1)
        access_logger.log(
            logging.DEBUG if path in PROBE_PATHS else logging.INFO,
            "%s %s %d %.1fms",
            method, path, status_code, duration_ms,
            extra={
                "method": method,
                "path": path,
                "route": route,
                "status": status_code,
                "duration_ms": duration_ms,
                "client_ip": client[0] if client else None,
            },
        )
