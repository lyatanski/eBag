from sqlalchemy import Select, exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ConflictError, NotFoundError, ValidationFailed
from app.models import Category, Product
from app.schemas import CategoryCreate, CategoryUpdate

# Arbitrary application-wide key for pg_advisory_xact_lock, serialising category moves.
_CATEGORY_MOVE_LOCK_KEY = 0x0EBA_6CA7


def subtree_ids(root_ids: list[int]) -> Select[tuple[int]]:
    """SELECT of the given category ids plus all of their descendants.

    UNION (not UNION ALL) de-duplicates rows, so the recursion terminates even if a cycle
    ever slipped into the data.
    """
    tree = select(Category.id).where(Category.id.in_(root_ids)).cte("category_subtree", recursive=True)
    tree = tree.union(select(Category.id).join(tree, Category.parent_id == tree.c.id))
    return select(tree.c.id)


def get_category(db: Session, category_id: int) -> Category:
    category = db.get(Category, category_id)
    if category is None:
        raise NotFoundError(f"Category {category_id} not found")
    return category


def list_categories(db: Session, *, limit: int, offset: int) -> tuple[list[Category], int]:
    total = db.scalar(select(func.count()).select_from(Category)) or 0
    items = db.scalars(select(Category).order_by(Category.id).limit(limit).offset(offset)).all()
    return list(items), total


def _ensure_parent_exists(db: Session, parent_id: int | None) -> None:
    if parent_id is not None and db.get(Category, parent_id) is None:
        raise ValidationFailed(f"Parent category {parent_id} does not exist")


def _ensure_name_free(db: Session, name: str, parent_id: int | None, exclude_id: int | None = None) -> None:
    stmt = select(Category.id).where(
        func.lower(Category.name) == name.lower(),
        Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id,
    )
    if exclude_id is not None:
        stmt = stmt.where(Category.id != exclude_id)
    if db.scalar(stmt) is not None:
        raise ConflictError(f"A category named '{name}' already exists under this parent")


def _commit(db: Session, conflict_message: str) -> None:
    # The explicit checks above give friendly errors; this catches what slips through
    # under concurrent writes (constraint enforced by the database).
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(conflict_message) from exc


def create_category(db: Session, data: CategoryCreate) -> Category:
    _ensure_parent_exists(db, data.parent_id)
    _ensure_name_free(db, data.name, data.parent_id)
    category = Category(name=data.name, parent_id=data.parent_id)
    db.add(category)
    _commit(db, "Category conflicts with a concurrent change; retry the request")
    db.refresh(category)
    return category


def update_category(db: Session, category_id: int, data: CategoryUpdate) -> Category:
    category = get_category(db, category_id)
    changes = data.changes()

    new_parent_id = changes.get("parent_id", category.parent_id)
    if "parent_id" in changes and new_parent_id is not None:
        _lock_category_moves(db)
        _ensure_parent_exists(db, new_parent_id)
        if new_parent_id in db.scalars(subtree_ids([category.id])).all():
            raise ValidationFailed("A category cannot be moved under itself or one of its descendants")

    new_name = changes.get("name", category.name)
    if "name" in changes or "parent_id" in changes:
        _ensure_name_free(db, new_name, new_parent_id, exclude_id=category.id)

    for field, value in changes.items():
        setattr(category, field, value)
    _commit(db, "Category conflicts with a concurrent change; retry the request")
    db.refresh(category)
    return category


def _lock_category_moves(db: Session) -> None:
    """Serialise moves until this transaction ends.

    Without it, two concurrent moves (A under B, B under A) could each pass the cycle check
    before the other commits, and together create a cycle. Moves are rare, so a single lock is
    cheap. Each statement under READ COMMITTED sees data committed before it started, so the
    cycle check after the lock sees the other move. SQLite allows only one writer at a time
    and needs no lock.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(_CATEGORY_MOVE_LOCK_KEY)))


def delete_category(db: Session, category_id: int) -> None:
    category = get_category(db, category_id)
    if db.scalar(select(exists().where(Category.parent_id == category_id))):
        raise ConflictError("Category has subcategories; move or delete them first")
    if db.scalar(select(exists().where(Product.category_id == category_id))):
        raise ConflictError("Category has products; move or delete them first")
    db.delete(category)
    _commit(db, "Category is still referenced; retry after removing its subcategories and products")
