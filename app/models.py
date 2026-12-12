from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

SKU_MAX_LENGTH = 64
TITLE_MAX_LENGTH = 255
CATEGORY_NAME_MAX_LENGTH = 120
IMAGE_URL_MAX_LENGTH = 2048
PRICE_PRECISION = 12
PRICE_SCALE = 2


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Category(TimestampMixin, Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(CATEGORY_NAME_MAX_LENGTH), nullable=False)
    # RESTRICT: deleting a category that still has children must be an explicit decision.
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )

    parent: Mapped["Category | None"] = relationship(remote_side=[id], back_populates="children")
    # passive_deletes="all": never null out children on delete, so the database's RESTRICT
    # rejects deleting a category that gained a child after the service checked for one.
    children: Mapped[list["Category"]] = relationship(back_populates="parent", passive_deletes="all")

    __table_args__ = (
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_own_parent"),
        # Sibling names are unique, case-insensitively. COALESCE makes root categories
        # (parent_id NULL) collide with each other too, which a plain UNIQUE would not.
        Index(
            "uq_categories_parent_name",
            func.coalesce(parent_id, 0),
            func.lower(name),
            unique=True,
        ),
    )


class Product(TimestampMixin, Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stored normalised (upper-case) so uniqueness is effectively case-insensitive.
    sku: Mapped[str] = mapped_column(String(SKU_MAX_LENGTH), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(TITLE_MAX_LENGTH), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    image_url: Mapped[str | None] = mapped_column(String(IMAGE_URL_MAX_LENGTH))
    price: Mapped[Decimal] = mapped_column(Numeric(PRICE_PRECISION, PRICE_SCALE), nullable=False)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    category: Mapped[Category] = relationship()

    __table_args__ = (
        CheckConstraint("price >= 0", name="price_non_negative"),
        Index("ix_products_price", "price"),
        # Trigram indexes keep case-insensitive substring search (ILIKE '%q%') on title
        # and SKU fast. PostgreSQL only; requires the pg_trgm extension.
        Index(
            "ix_products_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_products_sku_trgm",
            "sku",
            postgresql_using="gin",
            postgresql_ops={"sku": "gin_trgm_ops"},
        ).ddl_if(dialect="postgresql"),
    )
