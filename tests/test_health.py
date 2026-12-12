import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from app.db import PROBE_TIMEOUT_SECONDS, build_probe_engine, get_probe_engine
from app.main import create_app

# Nothing listens on port 1, so connecting fails at once with "connection refused".
UNREACHABLE_DB = "postgresql+psycopg://user:pw@127.0.0.1:1/db"


def _client(probe_engine: Engine) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_probe_engine] = lambda: probe_engine
    return TestClient(app)


@pytest.fixture
def unreachable_engine() -> Iterator[Engine]:
    engine = build_probe_engine(UNREACHABLE_DB)
    yield engine
    engine.dispose()


def test_ready_when_database_is_reachable(engine: Engine):
    with _client(engine) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_not_ready_when_database_is_unreachable(unreachable_engine: Engine, caplog):
    with _client(unreachable_engine) as client, caplog.at_level(logging.WARNING, logger="app"):
        response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert "Readiness check failed" in caplog.text


def test_live_even_when_database_is_unreachable(unreachable_engine: Engine):
    with _client(unreachable_engine) as client:
        response = client.get("/livez")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_old_health_path_is_gone(engine: Engine):
    with _client(engine) as client:
        assert client.get("/health").status_code == 404


def _connect_params(engine: Engine) -> dict:
    """The parameters the engine passes to the driver, captured without connecting."""
    captured: dict = {}

    @event.listens_for(engine, "do_connect")
    def capture(_dialect, _record, _args, params):
        captured.update(params)
        raise ConnectionAbortedError

    with pytest.raises(ConnectionAbortedError):
        engine.connect()
    return captured


def test_probe_engine_fails_fast(unreachable_engine: Engine):
    # A single connection of its own, a short wait for it, and a short connect timeout.
    pool = unreachable_engine.pool
    assert pool.size() == 1
    assert pool._max_overflow == 0
    assert pool.timeout() == PROBE_TIMEOUT_SECONDS
    assert _connect_params(unreachable_engine)["connect_timeout"] == PROBE_TIMEOUT_SECONDS


def test_probe_engine_keeps_connect_timeout_from_url():
    engine = build_probe_engine(f"{UNREACHABLE_DB}?connect_timeout=7")
    try:
        assert _connect_params(engine)["connect_timeout"] == "7"
    finally:
        engine.dispose()
