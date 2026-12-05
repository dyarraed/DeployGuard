"""Deterministic order creation and state transitions without I/O."""

from datetime import datetime

from deployguard.models import Order, OrderCreate, OrderStatus

_ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.CONFIRMED, OrderStatus.CANCELLED}),
    OrderStatus.CONFIRMED: frozenset({OrderStatus.COMPLETED, OrderStatus.CANCELLED}),
    OrderStatus.COMPLETED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
}


class InvalidStatusTransition(ValueError):
    """The requested transition is incompatible with the current order state."""


def create_order(data: OrderCreate, *, order_id: int, now: datetime) -> Order:
    """Construct a pending order using an externally assigned ID and explicit time."""
    validated = OrderCreate.model_validate(data)
    return Order(
        **validated.model_dump(),
        id=order_id,
        status=OrderStatus.PENDING,
        created_at=now,
        updated_at=now,
    )


def transition_order(
    order: Order, target_status: OrderStatus, *, now: datetime
) -> Order:
    """Return a validated new state, or the same object for an unchanged status."""
    if not isinstance(target_status, OrderStatus):
        raise ValueError("target_status must be an OrderStatus")
    if target_status == order.status:
        return order
    if target_status not in _ALLOWED_TRANSITIONS[order.status]:
        raise InvalidStatusTransition(
            f"Cannot transition from {order.status.value} to {target_status.value}"
        )
    updated = order.model_copy(update={"status": target_status, "updated_at": now})
    if updated.updated_at < order.updated_at:
        raise ValueError("A transition cannot move updated_at backward")
    return updated
