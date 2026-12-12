from fastapi import APIRouter, status

from app.api import API_PREFIX
from app.api.deps import DbSession, Pagination, ResourceId
from app.auth import WriteAccess
from app.schemas import CategoryCreate, CategoryRead, CategoryUpdate, Page
from app.services import categories as service

router = APIRouter(prefix=f"{API_PREFIX}/categories", tags=["categories"])


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[WriteAccess])
def create_category(body: CategoryCreate, db: DbSession) -> CategoryRead:
    return CategoryRead.model_validate(service.create_category(db, body))


@router.get("")
def list_categories(page: Pagination, db: DbSession) -> Page[CategoryRead]:
    items, total = service.list_categories(db, limit=page.limit, offset=page.offset)
    return Page(
        items=[CategoryRead.model_validate(c) for c in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{category_id}")
def get_category(category_id: ResourceId, db: DbSession) -> CategoryRead:
    return CategoryRead.model_validate(service.get_category(db, category_id))


@router.patch("/{category_id}", dependencies=[WriteAccess])
def update_category(category_id: ResourceId, body: CategoryUpdate, db: DbSession) -> CategoryRead:
    return CategoryRead.model_validate(service.update_category(db, category_id, body))


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[WriteAccess])
def delete_category(category_id: ResourceId, db: DbSession) -> None:
    service.delete_category(db, category_id)
