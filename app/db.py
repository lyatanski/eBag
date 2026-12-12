from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import Engine, MetaData, create_engine, event, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings
from app.observability import tracing

# Deterministic constraint names so Alembic migrations are stable across databases.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _with_statement_timeout(options: str | tuple[str, ...] | None, timeout_ms: int) -> str:
    """Libpq ``options`` with the default statement timeout prepended.

    ``connect_args`` replace ``options`` given in the database URL, so those are carried over
    here instead of being dropped. The timeout comes first so an explicit
    ``-c statement_timeout`` in the URL still wins.
    """
    if isinstance(options, tuple):
        options = " ".join(options)
    return " ".join(filter(None, [f"-c statement_timeout={timeout_ms}", options]))


def build_engine(url: str, **kwargs) -> Engine:
    if url.startswith("sqlite"):
        engine = create_engine(url, **kwargs)

        # SQLite ignores foreign keys unless asked; keep behaviour aligned with PostgreSQL.
        @event.listens_for(engine, "connect")
        def _enable_sqlite_fks(dbapi_conn, _record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    settings = get_settings()
    connect_args = dict(kwargs.pop("connect_args", {}))
    if settings.db_statement_timeout_ms:
        connect_args["options"] = _with_statement_timeout(
            connect_args.get("options") or make_url(url).query.get("options"),
            settings.db_statement_timeout_ms,
        )
    options = {
        "pool_size": settings.db_pool_size,
        "max_overflow": settings.db_max_overflow,
        "pool_pre_ping": True,
        "echo": settings.sql_echo,
    }
    return create_engine(url, connect_args=connect_args, **(options | kwargs))


# Upper bound, in seconds, for the readiness check to get a connection or open a new one.
PROBE_TIMEOUT_SECONDS = 2


def build_probe_engine(url: str) -> Engine:
    """Engine for the readiness check, separate from the one serving requests.

    With its own single-connection pool, the check neither queues behind request traffic for
    a connection (up to 30s under load) nor takes one away from it, and it fails within a
    couple of seconds when the database cannot be reached.
    """
    if url.startswith("sqlite"):
        return build_engine(url)
    connect_args = {} if "connect_timeout" in make_url(url).query else {"connect_timeout": PROBE_TIMEOUT_SECONDS}
    return build_engine(
        url, pool_size=1, max_overflow=0, pool_timeout=PROBE_TIMEOUT_SECONDS, connect_args=connect_args
    )


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_session_factory() -> sessionmaker[Session]:
    global _engine, _session_factory
    if _session_factory is None:
        _engine = build_engine(get_settings().database_url)
        tracing.instrument_engine(_engine)
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
    return _session_factory


def current_engine() -> Engine | None:
    """The engine serving requests, or None until the first request has created it."""
    return _engine


def get_db() -> Iterator[Session]:
    with get_session_factory()() as session:
        yield session


@lru_cache
def get_probe_engine() -> Engine:
    return build_probe_engine(get_settings().database_url)
