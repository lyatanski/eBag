import threading
import time

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import ValidationFailed
from app.main import create_app
from app.models import Category
from app.schemas import MAX_CATEGORY_FILTERS, MAX_ID, MAX_OFFSET, CategoryUpdate
from app.services import categories as category_service
from tests.conftest import USE_SQLITE

API = "/api/v1"


@pytest.fixture
def category(client):
    return client.post(f"{API}/categories", json={"name": "Clothing"}).json()


# --- Configuration ------------------------------------------------------------------------


def test_database_url_is_required(monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_api_docs_are_off_by_default():
    from fastapi.testclient import TestClient

    client = TestClient(create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_api_docs_can_be_enabled(settings_env):
    from fastapi.testclient import TestClient

    settings_env(DOCS_ENABLED="true")
    client = TestClient(create_app())
    assert client.get("/openapi.json").status_code == 200


# --- Bounds on ids, paging and filters ----------------------------------------------------


@pytest.mark.parametrize("bad_id", [MAX_ID + 1, 10**20])
def test_out_of_range_ids_are_rejected_not_server_errors(client, category, bad_id):
    product_body = {"sku": "X-1", "title": "x", "price": "1", "category_id": bad_id}
    responses = [
        client.get(f"{API}/products/{bad_id}"),
        client.get(f"{API}/categories/{bad_id}"),
        client.patch(f"{API}/products/{bad_id}", json={"title": "x"}),
        client.delete(f"{API}/categories/{bad_id}"),
        client.post(f"{API}/products", json=product_body),
        client.post(f"{API}/categories", json={"name": "x", "parent_id": bad_id}),
        client.patch(f"{API}/categories/{category['id']}", json={"parent_id": bad_id}),
        client.get(f"{API}/products/search", params={"category_id": bad_id}),
    ]
    assert [r.status_code for r in responses] == [422] * len(responses)


def test_largest_valid_id_is_a_clean_404(client):
    assert client.get(f"{API}/products/{MAX_ID}").status_code == 404


@pytest.mark.parametrize("path", ["/products", "/products/search", "/categories"])
def test_offset_is_capped(client, path):
    assert client.get(f"{API}{path}", params={"offset": MAX_OFFSET}).status_code == 200
    assert client.get(f"{API}{path}", params={"offset": MAX_OFFSET + 1}).status_code == 422
    assert client.get(f"{API}{path}", params={"offset": 10**20}).status_code == 422


def test_number_of_category_filters_is_capped(client):
    ok = [("category_id", i) for i in range(1, MAX_CATEGORY_FILTERS + 1)]
    too_many = [*ok, ("category_id", MAX_CATEGORY_FILTERS + 1)]
    assert client.get(f"{API}/products/search", params=ok).status_code == 200
    assert client.get(f"{API}/products/search", params=too_many).status_code == 422


# --- Text input ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["nul\x00byte", "bell\x07", "line\nbreak", "esc\x1b[31m", "c1\x85control"])
def test_control_characters_are_rejected_in_single_line_fields(client, category, text):
    body = {"sku": "C-1", "title": text, "price": "1", "category_id": category["id"]}
    assert client.post(f"{API}/products", json=body).status_code == 422
    assert client.post(f"{API}/categories", json={"name": text}).status_code == 422
    assert client.get(f"{API}/products/search", params={"q": text}).status_code == 422


def test_description_allows_line_breaks_but_not_nul(client, category):
    body = {"sku": "D-1", "title": "x", "price": "1", "category_id": category["id"]}
    ok = client.post(f"{API}/products", json=body | {"description": "line 1\r\nline 2\tend"})
    assert ok.status_code == 201
    bad = client.post(f"{API}/products", json=body | {"sku": "D-2", "description": "a\x00b"})
    assert bad.status_code == 422


# --- Image URLs ---------------------------------------------------------------------------


def post_image(client, category, url):
    body = {"sku": "IMG-1", "title": "x", "price": "1", "category_id": category["id"], "image_url": url}
    return client.post(f"{API}/products", json=body)


@pytest.mark.parametrize(
    "url",
    [
        "http://cdn.example.com/a.jpg",  # not https
        "https://169.254.169.254/latest/meta-data",  # cloud metadata endpoint
        "https://127.0.0.1/a.jpg",
        "https://2130706433/a.jpg",  # 127.0.0.1 written as a number
        "https://[::1]/a.jpg",
        "https://localhost/a.jpg",
        "https://intranet/a.jpg",
        "https://user:pass@cdn.example.com/a.jpg",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
    ],
)
def test_unsafe_image_urls_are_rejected(client, category, url):
    assert post_image(client, category, url).status_code == 422


def test_image_host_allowlist(client, category, settings_env):
    settings_env(IMAGE_ALLOWED_HOSTS='["cdn.example.com"]')
    assert post_image(client, category, "https://evil.example.org/a.jpg").status_code == 422
    assert post_image(client, category, "https://cdn.example.com.evil.org/a.jpg").status_code == 422
    assert post_image(client, category, "https://img.cdn.example.com/a.jpg").status_code == 201


# --- Concurrency --------------------------------------------------------------------------


@pytest.mark.skipif(USE_SQLITE, reason="needs PostgreSQL advisory locks")
def test_concurrent_moves_cannot_create_a_cycle(engine, make_category):
    a = make_category("A")
    b = make_category("B")
    outcome: dict[str, object] = {}

    def move_b_under_a() -> None:
        with Session(engine) as session:
            try:
                category_service.update_category(session, b.id, CategoryUpdate(parent_id=a.id))
                outcome["result"] = "moved"
            except ValidationFailed as exc:
                outcome["result"] = exc

    with Session(engine) as in_flight:
        # Another request is mid-way through moving A under B and holds the move lock.
        in_flight.execute(select(func.pg_advisory_xact_lock(category_service._CATEGORY_MOVE_LOCK_KEY)))
        worker = threading.Thread(target=move_b_under_a)
        worker.start()
        time.sleep(0.5)
        assert worker.is_alive(), "second move should wait for the first"
        in_flight.execute(update(Category).where(Category.id == a.id).values(parent_id=b.id))
        in_flight.commit()

    worker.join(timeout=10)
    assert isinstance(outcome["result"], ValidationFailed)
