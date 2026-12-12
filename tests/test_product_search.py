from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas import MAX_PAGE_SIZE, ProductSearchParams, ProductSort
from app.services.products import escape_like, search_products

SEARCH_URL = "/api/v1/products/search"


@pytest.fixture
def catalog(make_category, make_product):
    """A small catalog with a three-level category tree:

    Clothing
    ├── Shirts
    │   └── T-Shirts
    └── Shoes
    Electronics
    """
    clothing = make_category("Clothing")
    shirts = make_category("Shirts", clothing)
    tshirts = make_category("T-Shirts", shirts)
    shoes = make_category("Shoes", clothing)
    electronics = make_category("Electronics")

    products = {
        "oxford": make_product("SH-OXF-01", "Oxford Shirt", "49.99", shirts),
        "tee": make_product("TS-BASIC-01", "Basic Tee", "9.99", tshirts),
        "graphic": make_product("TS-GRAPHIC-02", "Graphic T-Shirt", "19.99", tshirts),
        "runner": make_product("SHOE-RUN-01", "Running Shoe", "89.00", shoes),
        "phone": make_product("EL-PHONE-01", "Smartphone", "699.00", electronics),
        "cable": make_product("EL-CABLE-01", "USB-C Cable 100%_copper", "10.00", electronics),
    }
    categories = {
        "clothing": clothing,
        "shirts": shirts,
        "tshirts": tshirts,
        "shoes": shoes,
        "electronics": electronics,
    }
    return categories, products


def run(db, **params):
    items, total = search_products(db, ProductSearchParams(**params))
    return [p.sku for p in items], total


# --- Text and SKU matching ----------------------------------------------------------------


def test_no_filters_returns_everything(db, catalog):
    skus, total = run(db)
    assert total == 6
    assert len(skus) == 6


def test_q_matches_title_case_insensitively(db, catalog):
    skus, total = run(db, q="sHiRt")
    assert set(skus) == {"SH-OXF-01", "TS-GRAPHIC-02"}
    assert total == 2


def test_q_matches_sku_substring(db, catalog):
    skus, _ = run(db, q="phone-0")
    assert skus == ["EL-PHONE-01"]


def test_q_matches_either_title_or_sku(db, make_category, make_product):
    cat = make_category("Misc")
    make_product("ZEBRA-1", "Striped mug", "5", cat)  # match via SKU only
    make_product("MUG-2", "Zebra mug", "5", cat)  # match via title only
    make_product("MUG-3", "Plain mug", "5", cat)  # no match

    skus, total = run(db, q="zebra", sort=ProductSort.TITLE_ASC)
    assert skus == ["ZEBRA-1", "MUG-2"]
    assert total == 2


def test_q_is_whitespace_trimmed(db, catalog):
    skus, _ = run(db, q="  oxford  ")
    assert skus == ["SH-OXF-01"]


@pytest.mark.parametrize("wildcard", ["%", "_", "100%", "%_"])
def test_q_treats_like_wildcards_literally(db, catalog, wildcard):
    skus, _ = run(db, q=wildcard)
    assert skus == ["EL-CABLE-01"]


def test_q_with_no_match_returns_empty_page(db, catalog):
    skus, total = run(db, q="does-not-exist")
    assert skus == []
    assert total == 0


def test_sku_filter_is_exact_and_case_insensitive(db, catalog):
    skus, _ = run(db, sku="ts-basic-01")
    assert skus == ["TS-BASIC-01"]


def test_sku_filter_does_not_match_partial_sku(db, catalog):
    skus, _ = run(db, sku="TS-BASIC")
    assert skus == []


# --- Price range --------------------------------------------------------------------------


def test_price_bounds_are_inclusive(db, catalog):
    skus, _ = run(db, min_price=Decimal("9.99"), max_price=Decimal("19.99"), sort=ProductSort.PRICE_ASC)
    assert skus == ["TS-BASIC-01", "EL-CABLE-01", "TS-GRAPHIC-02"]


def test_min_price_only(db, catalog):
    skus, _ = run(db, min_price=Decimal("89"), sort=ProductSort.PRICE_ASC)
    assert skus == ["SHOE-RUN-01", "EL-PHONE-01"]


def test_max_price_only(db, catalog):
    skus, _ = run(db, max_price=Decimal("10"), sort=ProductSort.PRICE_ASC)
    assert skus == ["TS-BASIC-01", "EL-CABLE-01"]


def test_equal_min_and_max_price_matches_exact_price(db, catalog):
    skus, _ = run(db, min_price=Decimal("49.99"), max_price=Decimal("49.99"))
    assert skus == ["SH-OXF-01"]


# --- Categories ---------------------------------------------------------------------------


def test_category_includes_all_descendants_by_default(db, catalog):
    categories, _ = catalog
    skus, total = run(db, category_id=[categories["clothing"].id])
    assert set(skus) == {"SH-OXF-01", "TS-BASIC-01", "TS-GRAPHIC-02", "SHOE-RUN-01"}
    assert total == 4


def test_category_without_subcategories_matches_direct_children_only(db, catalog):
    categories, _ = catalog
    skus, _ = run(db, category_id=[categories["shirts"].id], include_subcategories=False)
    assert skus == ["SH-OXF-01"]


def test_leaf_category(db, catalog):
    categories, _ = catalog
    skus, _ = run(db, category_id=[categories["tshirts"].id])
    assert set(skus) == {"TS-BASIC-01", "TS-GRAPHIC-02"}


def test_multiple_categories_are_ored(db, catalog):
    categories, _ = catalog
    skus, _ = run(db, category_id=[categories["shoes"].id, categories["electronics"].id])
    assert set(skus) == {"SHOE-RUN-01", "EL-PHONE-01", "EL-CABLE-01"}


def test_overlapping_categories_do_not_duplicate_products(db, catalog):
    categories, _ = catalog
    skus, total = run(db, category_id=[categories["clothing"].id, categories["shirts"].id])
    assert total == 4
    assert len(skus) == len(set(skus)) == 4


def test_unknown_category_returns_empty_result(db, catalog):
    skus, total = run(db, category_id=[999_999])
    assert skus == []
    assert total == 0


# --- Combining filters --------------------------------------------------------------------


def test_filters_are_combined_with_and(db, catalog):
    categories, _ = catalog
    skus, _ = run(
        db,
        q="t",
        category_id=[categories["clothing"].id],
        min_price=Decimal("10"),
        max_price=Decimal("50"),
    )
    assert set(skus) == {"SH-OXF-01", "TS-GRAPHIC-02"}


def test_conflicting_filters_return_nothing(db, catalog):
    categories, _ = catalog
    skus, _ = run(db, sku="EL-PHONE-01", category_id=[categories["clothing"].id])
    assert skus == []


# --- Sorting and pagination ---------------------------------------------------------------


def test_sort_by_price_descending(db, catalog):
    skus, _ = run(db, sort=ProductSort.PRICE_DESC, limit=3)
    assert skus == ["EL-PHONE-01", "SHOE-RUN-01", "SH-OXF-01"]


def test_relevance_ranks_exact_sku_then_sku_prefix_then_title_prefix(db, make_category, make_product):
    cat = make_category("Misc")
    make_product("XAB", "Contains ab inside", "1", cat)  # substring only
    make_product("AB-2", "Zeta", "1", cat)  # SKU prefix
    make_product("Q-1", "Ab title", "1", cat)  # title prefix
    make_product("AB", "Yak", "1", cat)  # exact SKU

    skus, _ = run(db, q="ab")
    assert skus == ["AB", "AB-2", "Q-1", "XAB"]


def test_relevance_without_q_falls_back_to_newest_first(db, catalog):
    skus, _ = run(db, limit=2)
    assert skus == ["EL-CABLE-01", "EL-PHONE-01"]


def test_pagination_returns_total_independent_of_page(db, catalog):
    first, total_1 = run(db, sort=ProductSort.PRICE_ASC, limit=4, offset=0)
    second, total_2 = run(db, sort=ProductSort.PRICE_ASC, limit=4, offset=4)
    assert total_1 == total_2 == 6
    assert len(first) == 4 and len(second) == 2
    assert not set(first) & set(second)


def test_ties_are_broken_deterministically(db, make_category, make_product):
    cat = make_category("Misc")
    for i in range(5):
        make_product(f"SAME-{i}", "Same", "5.00", cat)
    pages = [run(db, sort=ProductSort.PRICE_ASC, limit=2, offset=o)[0] for o in (0, 2, 4)]
    assert [sku for page in pages for sku in page] == [f"SAME-{i}" for i in range(5)]


def test_offset_past_end_returns_empty_page_with_total(db, catalog):
    skus, total = run(db, offset=100)
    assert skus == []
    assert total == 6


# --- Parameter validation -----------------------------------------------------------------


def test_min_price_above_max_price_is_rejected():
    with pytest.raises(ValidationError, match="min_price must be less than or equal to max_price"):
        ProductSearchParams(min_price=Decimal("10"), max_price=Decimal("5"))


@pytest.mark.parametrize(
    "params",
    [
        {"min_price": Decimal("-1")},
        {"max_price": Decimal("1.001")},
        {"limit": 0},
        {"limit": MAX_PAGE_SIZE + 1},
        {"offset": -1},
        {"q": "   "},
        {"category_id": [0]},
        {"sku": "bad sku!"},
        {"unknown": "x"},
    ],
)
def test_invalid_params_are_rejected(params):
    with pytest.raises(ValidationError):
        ProductSearchParams(**params)


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [("abc", "abc"), ("50%", "50\\%"), ("a_b", "a\\_b"), ("c:\\x", "c:\\\\x")],
)
def test_escape_like(raw, escaped):
    assert escape_like(raw) == escaped


# --- HTTP layer ---------------------------------------------------------------------------


def test_search_endpoint_parses_query_string(client, catalog):
    categories, _ = catalog
    response = client.get(
        SEARCH_URL,
        params=[
            ("category_id", categories["shoes"].id),
            ("category_id", categories["tshirts"].id),
            ("max_price", "20"),
            ("sort", "-price"),
        ],
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["limit"] == 20 and body["offset"] == 0
    assert [p["sku"] for p in body["items"]] == ["TS-GRAPHIC-02", "TS-BASIC-01"]
    assert body["items"][0]["price"] == "19.99"  # money is serialised as a string


@pytest.mark.parametrize(
    "query",
    [
        {"min_price": "10", "max_price": "5"},
        {"min_price": "abc"},
        {"limit": "1000"},
        {"sort": "popularity"},
        {"min_prce": "10"},  # typo'd filters must not be silently ignored
    ],
)
def test_search_endpoint_rejects_invalid_query(client, query):
    response = client.get(SEARCH_URL, params=query)
    assert response.status_code == 422


def test_search_route_is_not_shadowed_by_product_id_route(client):
    response = client.get(SEARCH_URL)
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "limit": 20, "offset": 0}
