from sqlalchemy import insert, select

from app.models import Category

URL = "/api/v1/categories"


def create(client, name, parent_id=None):
    response = client.post(URL, json={"name": name, "parent_id": parent_id})
    assert response.status_code == 201, response.text
    return response.json()


def test_create_and_get_category(client):
    root = create(client, "  Clothing ")
    child = create(client, "Shirts", root["id"])

    assert root["name"] == "Clothing"
    assert root["parent_id"] is None
    response = client.get(f"{URL}/{child['id']}")
    assert response.status_code == 200
    assert response.json()["parent_id"] == root["id"]


def test_list_categories_is_paginated(client):
    for name in ("A", "B", "C"):
        create(client, name)
    body = client.get(URL, params={"limit": 2, "offset": 1}).json()
    assert body["total"] == 3
    assert [c["name"] for c in body["items"]] == ["B", "C"]


def test_create_with_unknown_parent_is_rejected(client):
    response = client.post(URL, json={"name": "Orphan", "parent_id": 999})
    assert response.status_code == 422


def test_sibling_names_are_unique_case_insensitively(client):
    root = create(client, "Clothing")
    create(client, "Shirts", root["id"])
    assert client.post(URL, json={"name": "shirts", "parent_id": root["id"]}).status_code == 409
    assert client.post(URL, json={"name": "CLOTHING"}).status_code == 409


def test_same_name_allowed_under_different_parents(client):
    men = create(client, "Men")
    women = create(client, "Women")
    create(client, "Shoes", men["id"])
    create(client, "Shoes", women["id"])


def test_rename_and_move_category(client):
    a = create(client, "A")
    b = create(client, "B")
    response = client.patch(f"{URL}/{b['id']}", json={"name": "B2", "parent_id": a["id"]})
    assert response.status_code == 200
    assert response.json()["parent_id"] == a["id"]
    assert response.json()["name"] == "B2"

    response = client.patch(f"{URL}/{b['id']}", json={"parent_id": None})
    assert response.status_code == 200
    assert response.json()["parent_id"] is None


def test_move_into_own_subtree_is_rejected(client):
    a = create(client, "A")
    b = create(client, "B", a["id"])
    c = create(client, "C", b["id"])
    for target in (a, c):
        response = client.patch(f"{URL}/{a['id']}", json={"parent_id": target["id"]})
        assert response.status_code == 422, target


def test_move_causing_sibling_name_clash_is_rejected(client):
    a = create(client, "A")
    create(client, "Shoes", a["id"])
    other = create(client, "Shoes")
    response = client.patch(f"{URL}/{other['id']}", json={"parent_id": a["id"]})
    assert response.status_code == 409


def test_patch_rejects_null_name_and_unknown_fields(client):
    a = create(client, "A")
    assert client.patch(f"{URL}/{a['id']}", json={"name": None}).status_code == 422
    assert client.patch(f"{URL}/{a['id']}", json={"colour": "red"}).status_code == 422


def test_delete_category(client):
    a = create(client, "A")
    assert client.delete(f"{URL}/{a['id']}").status_code == 204
    assert client.get(f"{URL}/{a['id']}").status_code == 404


def test_delete_category_with_children_or_products_is_rejected(client):
    a = create(client, "A")
    b = create(client, "B", a["id"])
    assert client.delete(f"{URL}/{a['id']}").status_code == 409

    client.post(
        "/api/v1/products",
        json={"sku": "P-1", "title": "P", "price": "1.00", "category_id": b["id"]},
    )
    assert client.delete(f"{URL}/{b['id']}").status_code == 409


def test_child_added_after_the_check_blocks_delete(client, db, monkeypatch):
    """A subcategory created concurrently, after delete_category checked for children, must
    make the delete fail rather than be detached to the top level."""
    a = create(client, "A")
    original_scalar = db.scalar
    added = []

    def scalar_then_add_child(*args, **kwargs):
        result = original_scalar(*args, **kwargs)
        if not added:  # right after the "has subcategories?" check
            added.append(db.execute(insert(Category).values(name="Late", parent_id=a["id"])))
            db.commit()  # as another request would
        return result

    monkeypatch.setattr(db, "scalar", scalar_then_add_child)
    assert client.delete(f"{URL}/{a['id']}").status_code == 409
    monkeypatch.undo()
    assert client.get(f"{URL}/{a['id']}").status_code == 200
    assert db.scalars(select(Category.parent_id).where(Category.name == "Late")).one() == a["id"]


def test_missing_category_returns_404(client):
    assert client.get(f"{URL}/999").status_code == 404
    assert client.patch(f"{URL}/999", json={"name": "x"}).status_code == 404
    assert client.delete(f"{URL}/999").status_code == 404
