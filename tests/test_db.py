import pytest
from sqlalchemy import event

from app.db import build_engine


def connect_params(url: str, **kwargs) -> dict:
    """The parameters the engine would pass to the driver, captured without connecting."""
    engine = build_engine(url, **kwargs)
    captured: dict = {}

    @event.listens_for(engine, "do_connect")
    def capture(_dialect, _record, _args, params):
        captured.update(params)
        raise ConnectionAbortedError

    with pytest.raises(ConnectionAbortedError):
        engine.connect()
    engine.dispose()
    return captured


PG_URL = "postgresql+psycopg://user:pw@localhost:1/db"


def test_statement_timeout_is_set(settings_env):
    settings_env(DB_STATEMENT_TIMEOUT_MS="1234")
    assert connect_params(PG_URL)["options"] == "-c statement_timeout=1234"


def test_options_from_the_url_are_kept(settings_env):
    settings_env(DB_STATEMENT_TIMEOUT_MS="1234")
    params = connect_params(f"{PG_URL}?options=-csearch_path%3Dcatalog")
    assert params["options"] == "-c statement_timeout=1234 -csearch_path=catalog"


def test_options_from_connect_args_are_kept(settings_env):
    settings_env(DB_STATEMENT_TIMEOUT_MS="1234")
    params = connect_params(PG_URL, connect_args={"options": "-c search_path=catalog"})
    assert params["options"] == "-c statement_timeout=1234 -c search_path=catalog"


def test_no_timeout_leaves_options_untouched(settings_env):
    settings_env(DB_STATEMENT_TIMEOUT_MS="0")
    assert "options" not in connect_params(PG_URL)
    assert connect_params(f"{PG_URL}?options=-csearch_path%3Dcatalog")["options"] == "-csearch_path=catalog"
