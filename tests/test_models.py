"""Focused tests for order input boundaries, derived data, and validated updates."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from deployguard.models import (
    SQLITE_MAX_ID,
    Order,
    OrderCreate,
    OrderPatch,
    OrderStatus,
)

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


def make_order(**changes: object) -> Order:
    values: dict[str, object] = {
        "id": 1,
        "product_code": "BOOK-001",
        "quantity": 2,
        "unit_price_minor": 1250,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(changes)
    return Order.model_validate(values)


@pytest.mark.parametrize("quantity", [1, 100])
@pytest.mark.parametrize("price", [1, 1_000_000])
def test_integer_boundaries_and_total(quantity: int, price: int) -> None:
    order = make_order(quantity=quantity, unit_price_minor=price)
    assert order.total_minor == quantity * price
    assert type(order.total_minor) is int
    assert order.currency == "USD"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quantity", 0), ("quantity", 101), ("quantity", -1),
        ("unit_price_minor", 0), ("unit_price_minor", 1_000_001),
        ("unit_price_minor", -1),
    ],
)
def test_out_of_range_numbers(field: str, value: object) -> None:
    values = {"product_code": "A", "quantity": 1, "unit_price_minor": 1}
    values[field] = value
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(values)


@pytest.mark.parametrize("field", ["quantity", "unit_price_minor"])
@pytest.mark.parametrize("value", [True, False, 1.0, 1.5, "1", None])
def test_strict_integer_types(field: str, value: object) -> None:
    values = {"product_code": "A", "quantity": 1, "unit_price_minor": 1}
    values[field] = value
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(values)


@pytest.mark.parametrize("code", ["A", "A" * 40, "ABC_09-X", "9", "_", "-"])
def test_valid_product_codes(code: str) -> None:
    data = OrderCreate(product_code=code, quantity=1, unit_price_minor=1)
    assert data.product_code == code


def test_surrounding_whitespace_is_trimmed_before_length_validation() -> None:
    code = "A" * 40
    data = OrderCreate(product_code=f" \t{code}\r\n", quantity=1, unit_price_minor=1)
    assert data.product_code == code


@pytest.mark.parametrize(
    "code",
    ["", "   ", "A" * 41, "book", "Book-1", "A B", "A/B", "A.B",
     "A\nB", "A\tB", "Å", "Ａ", 123, True, None, b"ABC"],
)
def test_invalid_product_codes(code: object) -> None:
    with pytest.raises(ValidationError):
        OrderCreate(product_code=code, quantity=1, unit_price_minor=1)


@pytest.mark.parametrize(
    "field",
    ["id", "total_minor", "currency", "status", "created_at", "updated_at", "unknown"],
)
def test_create_rejects_server_fields_and_unexpected_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        OrderCreate.model_validate({
            "product_code": "A", "quantity": 1, "unit_price_minor": 1, field: 1,
        })


@pytest.mark.parametrize("field", ["product_code", "quantity", "unit_price_minor"])
def test_create_requires_each_input_field(field: str) -> None:
    values = {"product_code": "A", "quantity": 1, "unit_price_minor": 1}
    del values[field]
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(values)


@pytest.mark.parametrize("status", list(OrderStatus))
def test_patch_accepts_each_status(status: OrderStatus) -> None:
    assert OrderPatch(status=status.value).status is status


@pytest.mark.parametrize("status", [None, "", "PENDING", "shipped", 1, True])
def test_patch_rejects_invalid_status(status: object) -> None:
    with pytest.raises(ValidationError):
        OrderPatch(status=status)


def test_patch_requires_status() -> None:
    with pytest.raises(ValidationError):
        OrderPatch.model_validate({})


@pytest.mark.parametrize(
    "field",
    ["id", "product_code", "quantity", "unit_price_minor", "currency",
     "total_minor", "created_at", "updated_at", "unknown"],
)
def test_patch_rejects_every_other_field(field: str) -> None:
    with pytest.raises(ValidationError):
        OrderPatch.model_validate({"status": "confirmed", field: 1})


@pytest.mark.parametrize("order_id", [1, SQLITE_MAX_ID])
def test_sqlite_id_boundaries(order_id: int) -> None:
    assert make_order(id=order_id).id == order_id


@pytest.mark.parametrize("order_id", [0, -1, SQLITE_MAX_ID + 1, True, False, 1.0, "1"])
def test_invalid_order_ids(order_id: object) -> None:
    with pytest.raises(ValidationError):
        make_order(id=order_id)


@pytest.mark.parametrize("field", ["id", "created_at", "updated_at"])
def test_server_order_requires_identity_and_timestamps(field: str) -> None:
    values = make_order().model_dump(exclude_computed_fields=True)
    del values[field]
    with pytest.raises(ValidationError):
        Order.model_validate(values)


@pytest.mark.parametrize("currency", ["EUR", "usd", None, 1])
def test_currency_is_fixed(currency: object) -> None:
    with pytest.raises(ValidationError):
        make_order(currency=currency)


def test_serialization_includes_derived_total_and_round_trips_validated_fields() -> None:
    order = make_order()
    serialized = json.loads(order.model_dump_json())
    assert serialized["total_minor"] == 2500
    assert serialized["status"] == "pending"
    assert serialized["currency"] == "USD"
    assert serialized["created_at"].endswith("Z")
    assert Order.model_validate_json(
        order.model_dump_json(exclude_computed_fields=True)
    ) == order


def test_order_rejects_supplied_total() -> None:
    with pytest.raises(ValidationError):
        make_order(total_minor=1)


@pytest.mark.parametrize("field", ["created_at", "updated_at"])
def test_naive_timestamps_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        make_order(**{field: NOW.replace(tzinfo=None)})


@pytest.mark.parametrize("offset", [-7, 3, 5.5])
def test_aware_timestamps_normalize_to_utc(offset: float) -> None:
    local_time = NOW.astimezone(timezone(timedelta(hours=offset)))
    order = make_order(created_at=local_time, updated_at=local_time)
    assert order.created_at == NOW
    assert order.updated_at == NOW
    assert order.created_at.tzinfo is UTC
    assert order.updated_at.tzinfo is UTC


def test_updated_timestamp_cannot_precede_creation() -> None:
    with pytest.raises(ValidationError):
        make_order(updated_at=NOW - timedelta(microseconds=1))


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        (OrderCreate(product_code="A", quantity=1, unit_price_minor=1), "quantity", 2),
        (OrderPatch(status="pending"), "status", OrderStatus.CONFIRMED),
        (make_order(), "quantity", 2),
        (make_order(), "updated_at", NOW + timedelta(seconds=1)),
    ],
)
def test_models_are_immutable(model: object, field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        setattr(model, field, value)


@pytest.mark.parametrize(
    "update",
    [{"quantity": 0}, {"quantity": True}, {"unit_price_minor": "1"},
     {"product_code": "lower"}, {"id": 0}, {"currency": "EUR"},
     {"status": "invalid"}, {"total_minor": 9}, {"unknown": 1},
     {"updated_at": NOW.replace(tzinfo=None)},
     {"updated_at": NOW - timedelta(seconds=1)}],
)
def test_copy_updates_are_revalidated(update: dict[str, object]) -> None:
    order = make_order()
    with pytest.raises(ValidationError):
        order.model_copy(update=update)
    assert order.total_minor == 2500
    assert order.updated_at == NOW


@pytest.mark.parametrize("deep", [False, True])
def test_valid_copy_recalculates_total_without_mutating_original(deep: bool) -> None:
    original = make_order()
    updated = original.model_copy(update={"quantity": 3}, deep=deep)
    assert updated.quantity == 3
    assert updated.total_minor == 3750
    assert original.quantity == 2
    assert updated is not original


def test_request_copy_updates_preserve_validation() -> None:
    data = OrderCreate(product_code="A", quantity=1, unit_price_minor=1)
    with pytest.raises(ValidationError):
        data.model_copy(update={"quantity": "2"})
    with pytest.raises(ValidationError):
        OrderPatch(status="pending").model_copy(update={"id": 1})


def test_unchecked_constructed_request_is_revalidated() -> None:
    unchecked = OrderCreate.model_construct(
        product_code="A", quantity=True, unit_price_minor=1
    )
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(unchecked)
