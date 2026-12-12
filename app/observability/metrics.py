"""Prometheus metrics, served on their own port (``METRICS_PORT``) so they never pass through
the public gateway.

The registry lives in the process, so run one uvicorn worker per container and scale with
replicas: with more workers each would hold its own numbers, and only one can serve the port.
"""

import logging
from collections.abc import Callable, Iterable, Iterator

from prometheus_client import REGISTRY, Gauge, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from sqlalchemy.pool import QueuePool
from starlette.routing import BaseRoute, Route

from app.config import get_settings
from app.db import current_engine

logger = logging.getLogger(__name__)

# Includes 0.3s, the latency objective for reads, so the share of requests under it is exact.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0)

REQUEST_DURATION = Histogram(
    "http_server_request_duration_seconds",
    "Time to handle an HTTP request. The route is the path template, or 'unmatched'.",
    ["method", "route", "status_code"],
    buckets=LATENCY_BUCKETS,
)
ACTIVE_REQUESTS = Gauge("http_server_active_requests", "HTTP requests being handled")


def initialize_error_series(routes: Iterable[BaseRoute]) -> None:
    """Export a zero 500 count for each route and method before any request fails.

    A counter that first appears already at 5 looks to ``rate()`` and ``increase()`` like it
    never grew, so the first burst of errors on a route would be missing from the
    availability numbers and alerts. Starting from 0 makes it count.
    """
    for route in routes:
        if isinstance(route, Route):
            for method in route.methods or ():
                REQUEST_DURATION.labels(method, route.path, "500")


class DatabasePoolCollector(Collector):
    """Connection use of the pool that serves requests (not the readiness check's)."""

    def collect(self) -> Iterator[Metric]:
        engine = current_engine()
        pool = engine.pool if engine is not None else None
        if not isinstance(pool, QueuePool):
            return  # no engine yet, or one without a sized pool (SQLite in tests)
        connections = GaugeMetricFamily(
            "db_pool_connections", "Open database connections in the request pool", labels=["state"]
        )
        connections.add_metric(["in_use"], pool.checkedout())
        connections.add_metric(["idle"], pool.checkedin())
        yield connections
        settings = get_settings()
        yield GaugeMetricFamily(
            "db_pool_max_connections",
            "Most connections the request pool opens (DB_POOL_SIZE + DB_MAX_OVERFLOW)",
            value=settings.db_pool_size + settings.db_max_overflow,
        )


REGISTRY.register(DatabasePoolCollector())


def start_metrics_server(port: int) -> Callable[[], None]:
    """Serve ``/metrics`` on ``port`` in a background thread; returns a function that stops it."""
    try:
        server, thread = start_http_server(port)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot serve metrics on port {port} ({exc}). Run one worker per container "
            "(WEB_CONCURRENCY=1), or set METRICS_PORT to a free port, or 0 to turn metrics off."
        ) from exc
    logger.info("Serving metrics on port %d", port)

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join()

    return stop
