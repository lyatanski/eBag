import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Response, status
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.api import categories, products
from app.config import get_settings
from app.db import get_probe_engine
from app.errors import register_error_handlers
from app.observability import tracing
from app.observability.logs import configure_logging
from app.observability.metrics import initialize_error_series, start_metrics_server
from app.observability.middleware import RequestTelemetryMiddleware

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    docs = settings.docs_enabled

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop_metrics = start_metrics_server(settings.metrics_port) if settings.metrics_port else None
        try:
            yield
        finally:
            if stop_metrics is not None:
                stop_metrics()

    app = FastAPI(
        title="eBag Catalog Service",
        version="0.1.0",
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        lifespan=lifespan,
        telemetry=tracing.telemetry_config(),
    )
    register_error_handlers(app)
    app.add_middleware(RequestTelemetryMiddleware)
    for router in (categories.router, products.router):
        app.include_router(router)
        initialize_error_series(router.routes)

    # Liveness: is the process able to serve at all? Async, so it runs on the event loop and
    # answers even when every worker thread is busy or the database is down. A restart only
    # helps when the process itself is stuck, so it must not depend on anything external.
    @app.get("/livez", tags=["ops"])
    async def livez() -> dict[str, str]:
        return {"status": "ok"}

    # Readiness: should this instance get traffic? 503 while the database is unreachable, so
    # the load balancer stops routing here without the orchestrator restarting the process.
    @app.get("/readyz", tags=["ops"], responses={503: {"description": "Database unreachable"}})
    def readyz(response: Response, engine: Annotated[Engine, Depends(get_probe_engine)]) -> dict[str, str]:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            logger.warning("Readiness check failed: %s", exc)
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "unavailable"}
        return {"status": "ok"}

    return app


app = create_app()
