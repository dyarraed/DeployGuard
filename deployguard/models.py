"""Validated, immutable order data and request contracts."""

from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
    model_validator,
)

SQLITE_MAX_ID = 2**63 - 1
OrderId = Annotated[int, Field(strict=True, ge=1, le=SQLITE_MAX_ID)]
Quantity = Annotated[int, Field(strict=True, ge=1, le=100)]
UnitPriceMinor = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
ProductCode = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=40, pattern=r"^[A-Z0-9_-]+$"),
]


class OrderStatus(StrEnum):
    """The complete set of supported order states."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class _OrderModel(BaseModel):
    """Shared input protection and validated copying for these scalar models."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always"
    )

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        """Validate copies; Pydantic's default copy updates are otherwise unchecked."""
        data = self.model_dump(exclude_computed_fields=True)
        if update is not None:
            data.update(update)
        if deep:
            data = deepcopy(data)
        return type(self).model_validate(data)


class OrderCreate(_OrderModel):
    """Client-controlled fields accepted when creating an order."""

    product_code: ProductCode
    quantity: Quantity
    unit_price_minor: UnitPriceMinor

    @field_validator("product_code", mode="before")
    @classmethod
    def trim_product_code(cls, value: Any) -> Any:
        """Trim strings without converting other types or changing letter case."""
        return value.strip() if isinstance(value, str) else value


class OrderPatch(_OrderModel):
    """Only status can be supplied by a PATCH request."""

    status: OrderStatus


class Order(OrderCreate):
    """A server-side order; its total is always derived from validated values."""

    id: OrderId
    currency: Literal["USD"] = "USD"
    status: OrderStatus = OrderStatus.PENDING
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        """Store aware timestamps in UTC."""
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_timestamp_order(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at")
        return self

    @computed_field
    @property
    def total_minor(self) -> int:
        """Return the exact total in integer cents."""
        return self.quantity * self.unit_price_minor
