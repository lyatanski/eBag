from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ConflictError, NotFoundError, ValidationFailed
from app.models import Category, Product
from app.schemas import ProductCreate, ProductSearchParams, ProductSort, ProductUpdate
from app.services.categories import subtree_ids

LIKE_ESCAPE = "\\"


def escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input is matched literally."""
    return (
        value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", LIKE_ESCAPE + "%")
        .replace("_", LIKE_ESCAPE + "_")
    )


def get_product(db: Session, product_id: int) -> Product:
    product = db.get(Product, product_id)
    if product is None:
        raise NotFoundError(f"Product {product_id} not found")
    return product


def _ensure_category_exists(db: Session, category_id: int) -> None:
    if db.get(Category, category_id) is None:
        raise ValidationFailed(f"Category {category_id} does not exist")


def create_product(db: Session, data: ProductCreate) -> Product:
    _ensure_category_exists(db, data.category_id)
    if db.scalar(select(Product.id).where(Product.sku == data.sku)) is not None:
        raise ConflictError(f"A product with SKU '{data.sku}' already exists")

    product = Product(**data.model_dump())
    db.add(product)
    try:
        db.commit()
    except IntegrityError as exc:  # concurrent insert of the same SKU, or category deleted meanwhile
        db.rollback()
        raise ConflictError("Product conflicts with a concurrent change; retry the request") from exc
    db.refresh(product)
    return product


def update_product(db: Session, product_id: int, data: ProductUpdate) -> Product:
    product = get_product(db, product_id)
    changes = data.changes()
    if "category_id" in changes:
        _ensure_category_exists(db, changes["category_id"])
    for field, value in changes.items():
        setattr(product, field, value)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("Product conflicts with a concurrent change; retry the request") from exc
    db.refresh(product)
    return product


def delete_product(db: Session, product_id: int) -> None:
    db.delete(get_product(db, product_id))
    db.commit()


def search_products(db: Session, params: ProductSearchParams) -> tuple[list[Product], int]:
    """Filter products; all given filters are combined with AND. Returns (page, total)."""
    stmt = select(Product)

    if params.q is not None:
        pattern = f"%{escape_like(params.q)}%"
        stmt = stmt.where(
            or_(
                Product.title.ilike(pattern, escape=LIKE_ESCAPE),
                Product.sku.ilike(pattern, escape=LIKE_ESCAPE),
            )
        )
    if params.sku is not None:
        stmt = stmt.where(Product.sku == params.sku)
    if params.min_price is not None:
        stmt = stmt.where(Product.price >= params.min_price)
    if params.max_price is not None:
        stmt = stmt.where(Product.price <= params.max_price)
    if params.category_id:
        category_ids = (
            subtree_ids(params.category_id) if params.include_subcategories else params.category_id
        )
        stmt = stmt.where(Product.category_id.in_(category_ids))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = db.scalars(
        stmt.order_by(*_ordering(params)).limit(params.limit).offset(params.offset)
    ).all()
    return list(page), total


def _ordering(params: ProductSearchParams) -> list:
    # Every ordering ends with Product.id so pagination is stable across requests.
    match params.sort:
        case ProductSort.PRICE_ASC:
            return [Product.price.asc(), Product.id.asc()]
        case ProductSort.PRICE_DESC:
            return [Product.price.desc(), Product.id.desc()]
        case ProductSort.TITLE_ASC:
            return [Product.title.asc(), Product.id.asc()]
        case ProductSort.TITLE_DESC:
            return [Product.title.desc(), Product.id.desc()]
        case ProductSort.OLDEST:
            return [Product.created_at.asc(), Product.id.asc()]
        case ProductSort.NEWEST:
            return [Product.created_at.desc(), Product.id.desc()]
        case ProductSort.RELEVANCE if params.q is not None:
            escaped = escape_like(params.q)
            rank = case(
                (Product.sku == params.q.upper(), 0),
                (Product.sku.ilike(f"{escaped}%", escape=LIKE_ESCAPE), 1),
                (Product.title.ilike(f"{escaped}%", escape=LIKE_ESCAPE), 2),
                else_=3,
            )
            return [rank, Product.title.asc(), Product.id.asc()]
        case _:  # relevance without a text query: newest first
            return [Product.created_at.desc(), Product.id.desc()]
