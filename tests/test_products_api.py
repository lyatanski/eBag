import pytest

URL = "/api/v1/products"


@pytest.fixture
def category_id(client):
    return client.post("/api/v1/categories", json={"name": "Clothing"}).json()["id"]


@pytest.fixture
def payload(category_id):
    return {
        "sku": " ts-001 ",
        "title": "Basic Tee",
        "description": "100% cotton",
        "image_url": "https://cdn.example.com/img/ts-001.jpg",
        "price": "19.99",
        "category_id": category_id,
    }


def test_create_and_get_product(client, payload):
    response = client.post(URL, json=payload)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["sku"] == "TS-001"  # normalised
    assert created["price"] == "19.99"
    assert created["image_url"] == payload["image_url"]

    fetched = client.get(f"{URL}/{created['id']}").json()
    assert fetched == created


def test_list_products_newest_first(client, payload):
    for i in range(3):
        client.post(URL, json=payload | {"sku": f"P-{i}"})
    body = client.get(URL, params={"limit": 2}).json()
    assert body["total"] == 3
    assert [p["sku"] for p in body["items"]] == ["P-2", "P-1"]


def test_duplicate_sku_is_rejected_case_insensitively(client, payload):
    assert client.post(URL, json=payload).status_code == 201
    response = client.post(URL, json=payload | {"sku": "TS-001"})
    assert response.status_code == 409


def test_unknown_category_is_rejected(client, payload):
    response = client.post(URL, json=payload | {"category_id": 999})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "override",
    [
        {"price": "-1"},
        {"price": "1.999"},
        {"price": "10000000000.00"},
        {"price": "NaN"},
        {"price": "Infinity"},
        {"price": None},
        {"sku": "has space"},
        {"sku": ""},
        {"sku": "X" * 65},
        {"sku": "ß" * 64},  # upper-cases to 128 characters
        {"sku": "CAFÉ-1"},
        {"title": "   "},
        {"image_url": "not a url"},
        {"image_url": "ftp://example.com/a.png"},
        {"category_id": 0},
        {"unexpected": True},
    ],
)
def test_invalid_payload_is_rejected(client, payload, override):
    response = client.post(URL, json=payload | override)
    assert response.status_code == 422, override


def test_patch_updates_only_given_fields(client, payload, category_id):
    product = client.post(URL, json=payload).json()
    other_category = client.post("/api/v1/categories", json={"name": "Sale"}).json()["id"]

    response = client.patch(
        f"{URL}/{product['id']}",
        json={"price": "15.00", "category_id": other_category, "image_url": None},
    )
    assert response.status_code == 200
    updated = response.json()
    assert updated["price"] == "15.00"
    assert updated["category_id"] == other_category
    assert updated["image_url"] is None
    assert updated["title"] == product["title"]
    assert updated["description"] == product["description"]


@pytest.mark.parametrize(
    "body",
    [{"title": None}, {"price": None}, {"category_id": 999}, {"sku": "NEW-SKU"}],
)
def test_patch_rejects_invalid_changes(client, payload, body):
    product = client.post(URL, json=payload).json()
    response = client.patch(f"{URL}/{product['id']}", json=body)
    assert response.status_code == 422, body


def test_delete_product(client, payload):
    product = client.post(URL, json=payload).json()
    assert client.delete(f"{URL}/{product['id']}").status_code == 204
    assert client.get(f"{URL}/{product['id']}").status_code == 404


def test_missing_product_returns_404(client):
    assert client.get(f"{URL}/999").status_code == 404
    assert client.patch(f"{URL}/999", json={"title": "x"}).status_code == 404
    assert client.delete(f"{URL}/999").status_code == 404
