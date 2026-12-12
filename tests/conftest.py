"""Test fixtures.

Tests run against in-memory SQLite by default. Set TEST_DATABASE_URL to a PostgreSQL URL
(e.g. postgresql+psycopg://postgres:postgres@localhost:5432/ebag_test) to run the same suite
against the production database engine. The target database is wiped between tests.
"""

import os
from collections.abc import Iterator
from decimal import Decimal

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or "sqlite://"
USE_SQLITE = TEST_DATABASE_URL.startswith("sqlite")

# Settings are read from the environment, so set it before the app is imported.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["OIDC_ISSUER"] = "https://idp.test/realms/ebag"
os.environ["OIDC_AUDIENCE"] = "ebag-catalog"
for _name in list(os.environ):
    if _name.startswith("OIDC_") and _name not in {"OIDC_ISSUER", "OIDC_AUDIENCE"}:
        del os.environ[_name]
os.environ.pop("DOCS_ENABLED", None)
os.environ.pop("IMAGE_ALLOWED_HOSTS", None)
os.environ.pop("LOG_FORMAT", None)
# No metrics server or trace export unless a test asks for one.
os.environ["METRICS_PORT"] = "0"
for _name in list(os.environ):
    if _name.startswith("OTEL_"):
        del os.environ[_name]

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import Engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import Base, build_engine, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Category, Product  # noqa: E402
from app.observability import tracing  # noqa: E402
from tests.fake_idp import FakeIdP  # noqa: E402


@pytest.fixture(autouse=True)
def settings_env(monkeypatch: pytest.MonkeyPatch):
    """Set (or, with None, remove) environment variables for one test and reload settings."""

    def _reload() -> None:
        get_settings.cache_clear()
        auth.get_verifier.cache_clear()
        tracing.get_tracer_provider.cache_clear()

    def _set(**env: str | None) -> None:
        for name, value in env.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        _reload()

    _reload()
    yield _set
    _reload()


@pytest.fixture(autouse=True)
def idp(monkeypatch: pytest.MonkeyPatch, settings_env) -> FakeIdP:
    fake = FakeIdP()
    monkeypatch.setattr(auth, "fetch_json", fake.fetch_json)
    return fake


@pytest.fixture(scope="session")
def postgres_engine() -> Iterator[Engine]:
    engine = build_engine(TEST_DATABASE_URL)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def engine(request: pytest.FixtureRequest) -> Iterator[Engine]:
    if USE_SQLITE:
        # A fresh in-memory database per test: fast and fully isolated.
        engine = build_engine(
            TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(engine)
        yield engine
        engine.dispose()
    else:
        engine = request.getfixturevalue("postgres_engine")
        yield engine
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        with engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def db(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        yield session


def _client(db: Session, headers: dict[str, str]) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, headers=headers)


@pytest.fixture
def client(db: Session, idp: FakeIdP) -> Iterator[TestClient]:
    """Client with an access token that allows writes."""
    with _client(db, {"Authorization": f"Bearer {idp.token()}"}) as test_client:
        yield test_client


@pytest.fixture
def anon_client(db: Session) -> Iterator[TestClient]:
    """Client without credentials."""
    with _client(db, {}) as test_client:
        yield test_client


@pytest.fixture
def make_category(db: Session):
    def _make(name: str, parent: Category | None = None) -> Category:
        category = Category(name=name, parent_id=parent.id if parent else None)
        db.add(category)
        db.commit()
        return category

    return _make


@pytest.fixture
def make_product(db: Session):
    def _make(sku: str, title: str, price: str, category: Category, description: str = "") -> Product:
        product = Product(
            sku=sku, title=title, price=Decimal(price), category_id=category.id, description=description
        )
        db.add(product)
        db.commit()
        return product

    return _make
