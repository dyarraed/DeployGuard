"""Tests of deterministic creation and the complete status-transition matrix."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from deployguard.models import SQLITE_MAX_ID, Order, OrderCreate, OrderStatus
from deployguard.orders import InvalidStatusTransition, create_order, transition_order

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)


def make_order(status: OrderStatus = OrderStatus.PENDING) -> Order:
    return Order(
        id=1, product_code="A", quantity=2, unit_price_minor=1250,
        status=status, created_at=NOW, updated_at=LATER,
    )


def test_creation_is_deterministic_pending_and_server_controlled() -> None:
    data = OrderCreate(product_code=" A ", quantity=2, unit_price_minor=1250)
    first = create_order(data, order_id=1, now=NOW)
    second = create_order(data, order_id=1, now=NOW)
    assert first == second
    assert first.id == 1
    assert first.status is OrderStatus.PENDING
    assert first.created_at == first.updated_at == NOW
    assert first.currency == "USD"
    assert first.total_minor == 2500


@pytest.mark.parametrize("order_id", [1, SQLITE_MAX_ID])
def test_creation_accepts_valid_id_boundaries(order_id: int) -> None:
    data = OrderCreate(product_code="A", quantity=1, unit_price_minor=1)
    assert create_order(data, order_id=order_id, now=NOW).id == order_id


@pytest.mark.parametrize("order_id", [0, SQLITE_MAX_ID + 1, True, 1.0, "1"])
def test_creation_rejects_invalid_id(order_id: object) -> None:
    data = OrderCreate(product_code="A", quantity=1, unit_price_minor=1)
    with pytest.raises(ValidationError):
        create_order(data, order_id=order_id, now=NOW)


def test_creation_rejects_naive_time() -> None:
    data = OrderCreate(product_code="A", quantity=1, unit_price_minor=1)
    with pytest.raises(ValidationError):
        create_order(data, order_id=1, now=NOW.replace(tzinfo=None))


def test_creation_normalizes_explicit_time_to_utc() -> None:
    local = NOW.astimezone(timezone(timedelta(hours=3)))
    data = OrderCreate(product_code="A", quantity=1, unit_price_minor=1)
    order = create_order(data, order_id=1, now=local)
    assert order.created_at == order.updated_at == NOW
    assert order.created_at.tzinfo is UTC
    assert order.updated_at.tzinfo is UTC


def test_creation_revalidates_unchecked_input_model() -> None:
    data = OrderCreate.model_construct(
        product_code="lowercase", quantity=1, unit_price_minor=1
    )
    with pytest.raises(ValidationError):
        create_order(data, order_id=1, now=NOW)


@pytest.mark.parametrize("current", list(OrderStatus))
@pytest.mark.parametrize("target", list(OrderStatus))
def test_complete_transition_matrix(current: OrderStatus, target: OrderStatus) -> None:
    allowed = {
        (OrderStatus.PENDING, OrderStatus.CONFIRMED),
        (OrderStatus.PENDING, OrderStatus.CANCELLED),
        (OrderStatus.CONFIRMED, OrderStatus.COMPLETED),
        (OrderStatus.CONFIRMED, OrderStatus.CANCELLED),
    }
    original = make_order(current)
    snapshot = original.model_dump()
    if current == target:
        assert transition_order(original, target, now=LATER + timedelta(seconds=1)) is original
    elif (current, target) in allowed:
        updated = transition_order(original, target, now=LATER + timedelta(seconds=1))
        assert updated is not original
        assert updated.status is target
        assert updated.updated_at == LATER + timedelta(seconds=1)
        assert updated.created_at == original.created_at
        for field in ("id", "product_code", "quantity", "unit_price_minor", "currency", "total_minor"):
            assert getattr(updated, field) == getattr(original, field)
    else:
        with pytest.raises(InvalidStatusTransition):
            transition_order(original, target, now=LATER + timedelta(seconds=1))
    assert original.model_dump() == snapshot


@pytest.mark.parametrize("current", list(OrderStatus))
def test_repeated_status_preserves_original_and_ignores_unused_time(current: OrderStatus) -> None:
    original = make_order(current)
    assert transition_order(original, current, now=NOW) is original
    assert original.updated_at == LATER


def test_effective_transition_rejects_time_between_creation_and_last_update() -> None:
    original = make_order()
    with pytest.raises(ValueError, match="backward"):
        transition_order(original, OrderStatus.CONFIRMED, now=NOW + timedelta(minutes=1))
    assert original.status is OrderStatus.PENDING
    assert original.updated_at == LATER


def test_effective_transition_rejects_time_before_creation() -> None:
    with pytest.raises(ValidationError):
        transition_order(make_order(), OrderStatus.CONFIRMED, now=NOW - timedelta(seconds=1))


def test_effective_transition_rejects_naive_time() -> None:
    with pytest.raises(ValidationError):
        transition_order(make_order(), OrderStatus.CONFIRMED, now=LATER.replace(tzinfo=None))


def test_effective_transition_allows_equal_update_time() -> None:
    updated = transition_order(make_order(), OrderStatus.CONFIRMED, now=LATER)
    assert updated.updated_at == LATER


def test_effective_transition_normalizes_offset_time() -> None:
    local = (LATER + timedelta(seconds=1)).astimezone(timezone(timedelta(hours=-5)))
    updated = transition_order(make_order(), OrderStatus.CONFIRMED, now=local)
    assert updated.updated_at == LATER + timedelta(seconds=1)
    assert updated.updated_at.tzinfo is UTC


def test_transition_requires_typed_status() -> None:
    with pytest.raises(ValueError, match="OrderStatus"):
        transition_order(make_order(), "confirmed", now=LATER)
