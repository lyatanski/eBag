import ipaddress
import re
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, ClassVar, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from app.config import get_settings
from app.models import (
    CATEGORY_NAME_MAX_LENGTH,
    IMAGE_URL_MAX_LENGTH,
    PRICE_PRECISION,
    PRICE_SCALE,
    SKU_MAX_LENGTH,
    TITLE_MAX_LENGTH,
)

SKU_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9._-]*$")
DESCRIPTION_MAX_LENGTH = 10_000
MAX_PAGE_SIZE = 100
# Deep offsets make the database scan and discard every skipped row; past this, clients
# should narrow their filters instead.
MAX_OFFSET = 10_000
MAX_CATEGORY_FILTERS = 50
# Primary keys are PostgreSQL INTEGER columns; larger values would fail inside the database.
MAX_ID = 2**31 - 1

# C0/C1 control characters and DEL. PostgreSQL rejects NUL outright, and none of these
# belong in catalog text.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# The same, except tab and line breaks, which are legitimate in multi-line text.
_CONTROL_CHARS_MULTILINE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _reject_control_chars(pattern: re.Pattern[str]):
    def check(value: str) -> str:
        if pattern.search(value):
            raise ValueError("must not contain control characters")
        return value

    return AfterValidator(check)


def _normalise_sku(value: str) -> str:
    value = value.strip()
    # Checked before upper-casing: some non-ASCII letters grow ("ß" -> "SS"), which would slip
    # past the length limit. ASCII upper-casing keeps the length.
    if not value.isascii():
        raise ValueError("SKU must contain only ASCII letters, digits, '.', '_' or '-'")
    value = value.upper()
    if not SKU_PATTERN.fullmatch(value):
        raise ValueError(
            "SKU must start with a letter or digit and contain only letters, digits, '.', '_' or '-'"
        )
    return value


_HTTP_URL = TypeAdapter(HttpUrl)


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _validate_image_url(value: str) -> str:
    """Image URLs end up being fetched by browsers, CDNs or thumbnailers, so only accept
    public https URLs on named hosts (and, if configured, only on allowed hosts). This keeps
    the catalog from pointing other systems at internal addresses."""
    try:
        url = _HTTP_URL.validate_python(value)
    except ValidationError:
        raise ValueError("must be a valid https URL") from None
    if url.scheme != "https":
        raise ValueError("must use https")
    if url.username or url.password:
        raise ValueError("must not contain credentials")
    host = (url.host or "").lower().rstrip(".")
    if _is_ip_address(host):
        raise ValueError("must use a domain name, not an IP address")
    if "." not in host:
        raise ValueError("must use a fully qualified domain name")
    allowed = get_settings().image_allowed_hosts
    if allowed and not any(host == h or host.endswith("." + h) for h in allowed):
        raise ValueError("host is not in the list of allowed image hosts")
    normalised = str(url)
    if len(normalised) > IMAGE_URL_MAX_LENGTH:
        raise ValueError(f"URL must be at most {IMAGE_URL_MAX_LENGTH} characters")
    return normalised


Sku = Annotated[
    str,
    StringConstraints(min_length=1, max_length=SKU_MAX_LENGTH),
    AfterValidator(_normalise_sku),
]
Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=TITLE_MAX_LENGTH),
    _reject_control_chars(_CONTROL_CHARS),
]
Description = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=DESCRIPTION_MAX_LENGTH),
    _reject_control_chars(_CONTROL_CHARS_MULTILINE),
]
CategoryName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=CATEGORY_NAME_MAX_LENGTH),
    _reject_control_chars(_CONTROL_CHARS),
]
ImageUrl = Annotated[str, AfterValidator(_validate_image_url)]
Price = Annotated[Decimal, Field(ge=0, max_digits=PRICE_PRECISION, decimal_places=PRICE_SCALE)]
Id = Annotated[int, Field(gt=0, le=MAX_ID)]
SearchText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=TITLE_MAX_LENGTH),
    _reject_control_chars(_CONTROL_CHARS),
]
Limit = Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)]
Offset = Annotated[int, Field(ge=0, le=MAX_OFFSET)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _PatchModel(_StrictModel):
    """Partial update: omitted fields are left alone; explicit null is only allowed where the
    column is nullable (listed in ``nullable_fields``)."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> Self:
        for name in self.model_fields_set:
            if getattr(self, name) is None and name not in self.nullable_fields:
                raise ValueError(f"'{name}' cannot be null")
        return self

    def changes(self) -> dict:
        return self.model_dump(exclude_unset=True)


# --- Categories ---------------------------------------------------------------------------


class CategoryCreate(_StrictModel):
    name: CategoryName
    parent_id: Id | None = None


class CategoryUpdate(_PatchModel):
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"parent_id"})

    name: CategoryName | None = None
    parent_id: Id | None = None


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    parent_id: int | None
    created_at: datetime
    updated_at: datetime


# --- Products -----------------------------------------------------------------------------


class ProductCreate(_StrictModel):
    sku: Sku
    title: Title
    description: Description = ""
    image_url: ImageUrl | None = None
    price: Price
    category_id: Id


class ProductUpdate(_PatchModel):
    """SKU is deliberately not updatable: it is the business identifier that other systems
    (orders, inventory) reference. Changing it means creating a new product."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset({"image_url"})

    title: Title | None = None
    description: Description | None = None
    image_url: ImageUrl | None = None
    price: Price | None = None
    category_id: Id | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    title: str
    description: str
    image_url: str | None
    # Serialised as a string in JSON to avoid float rounding of money.
    price: Decimal
    category_id: int
    created_at: datetime
    updated_at: datetime


# --- Search & pagination ------------------------------------------------------------------


class ProductSort(StrEnum):
    RELEVANCE = "relevance"  # exact SKU match first, then title; falls back to newest
    PRICE_ASC = "price"
    PRICE_DESC = "-price"
    TITLE_ASC = "title"
    TITLE_DESC = "-title"
    NEWEST = "-created_at"
    OLDEST = "created_at"


class ProductSearchParams(_StrictModel):
    q: SearchText | None = Field(None, description="Case-insensitive substring match on title or SKU.")
    sku: Sku | None = Field(None, description="Exact SKU match (case-insensitive).")
    min_price: Price | None = Field(None, description="Inclusive lower price bound.")
    max_price: Price | None = Field(None, description="Inclusive upper price bound.")
    category_id: list[Id] = Field(
        default_factory=list,
        max_length=MAX_CATEGORY_FILTERS,
        description="Restrict to these categories. Repeat the parameter to pass several.",
    )
    include_subcategories: bool = Field(
        True, description="Also match products in descendants of the given categories."
    )
    sort: ProductSort = ProductSort.RELEVANCE
    limit: Limit = 20
    offset: Offset = 0

    @model_validator(mode="after")
    def _check_price_range(self) -> Self:
        if self.min_price is not None and self.max_price is not None and self.min_price > self.max_price:
            raise ValueError("min_price must be less than or equal to max_price")
        return self


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
