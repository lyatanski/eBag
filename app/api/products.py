from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api import API_PREFIX
from app.api.deps import DbSession, Pagination, ResourceId
from app.auth import WriteAccess
from app.schemas import (
    Page,
    ProductCreate,
    ProductRead,
    ProductSearchParams,
    ProductSort,
    ProductUpdate,
)
from app.services import products as service

router = APIRouter(prefix=f"{API_PREFIX}/products", tags=["products"])


def _page(items, total: int, limit: int, offset: int) -> Page[ProductRead]:
    return Page(
        items=[ProductRead.model_validate(p) for p in items], total=total, limit=limit, offset=offset
    )


@router.get("/search")
def search_products(params: Annotated[ProductSearchParams, Query()], db: DbSession) -> Page[ProductRead]:
    """Search and filter products. All filters are optional and combined with AND.

    Examples: `?q=shirt`, `?sku=TS-001`, `?min_price=10&max_price=50`,
    `?category_id=3&category_id=7&include_subcategories=false`, `?sort=-price&limit=50`.
    """
    items, total = service.search_products(db, params)
    return _page(items, total, params.limit, params.offset)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[WriteAccess])
def create_product(body: ProductCreate, db: DbSession) -> ProductRead:
    return ProductRead.model_validate(service.create_product(db, body))


@router.get("")
def list_products(page: Pagination, db: DbSession) -> Page[ProductRead]:
    params = ProductSearchParams(limit=page.limit, offset=page.offset, sort=ProductSort.NEWEST)
    items, total = service.search_products(db, params)
    return _page(items, total, page.limit, page.offset)


@router.get("/{product_id}")
def get_product(product_id: ResourceId, db: DbSession) -> ProductRead:
    return ProductRead.model_validate(service.get_product(db, product_id))


@router.patch("/{product_id}", dependencies=[WriteAccess])
def update_product(product_id: ResourceId, body: ProductUpdate, db: DbSession) -> ProductRead:
    return ProductRead.model_validate(service.update_product(db, product_id, body))


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[WriteAccess])
def delete_product(product_id: ResourceId, db: DbSession) -> None:
    service.delete_product(db, product_id)
