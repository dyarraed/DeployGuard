"""Four business endpoints, health, and independent Prometheus exposition."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel
from prometheus_client import CONTENT_TYPE_LATEST

from deployguard.db import OrderRepository
from deployguard.http import endpoint_responses
from deployguard.models import SQLITE_MAX_ID, Order, OrderCreate, OrderPatch

router = APIRouter()


class OrderListResponse(BaseModel):
    items: list[Order]
    limit: int
    offset: int


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


def get_repository(request: Request) -> OrderRepository:
    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        raise HTTPException(status_code=503)
    return repository


def get_now() -> datetime:
    """One replaceable clock boundary; business functions remain deterministic."""
    return datetime.now(UTC)


Repository = Annotated[OrderRepository, Depends(get_repository)]
CurrentTime = Annotated[datetime, Depends(get_now)]
HttpOrderId = Annotated[int, Path(ge=1, le=SQLITE_MAX_ID)]


@router.get(
    "/orders", response_model=OrderListResponse, tags=["Orders"],
    summary="List orders in ascending ID order",
    responses=endpoint_responses(200, (422, 503)),
)
def list_orders(
    repository: Repository,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=SQLITE_MAX_ID)] = 0,
) -> OrderListResponse:
    return OrderListResponse(
        items=repository.list_orders(limit=limit, offset=offset),
        limit=limit, offset=offset,
    )


@router.post(
    "/orders", response_model=Order, status_code=201, tags=["Orders"],
    summary="Create a pending single-item order",
    responses=endpoint_responses(201, (422, 503), location=True),
)
def post_order(
    data: OrderCreate, response: Response, repository: Repository, now: CurrentTime
) -> Order:
    order = repository.create(data, now=now)
    response.headers["Location"] = f"/orders/{order.id}"
    return order


@router.get(
    "/orders/{id}", response_model=Order, tags=["Orders"],
    summary="Retrieve an order",
    responses=endpoint_responses(200, (404, 422, 503)),
)
def get_order(id: HttpOrderId, repository: Repository) -> Order:
    return repository.get(id)


@router.patch(
    "/orders/{id}", response_model=Order, tags=["Orders"],
    summary="Apply an allowed order status transition",
    responses=endpoint_responses(200, (404, 409, 422, 503)),
)
def patch_order(
    id: HttpOrderId, data: OrderPatch, repository: Repository, now: CurrentTime
) -> Order:
    return repository.update_status(id, data.status, now=now)


@router.get(
    "/health", response_model=HealthResponse, tags=["Health"],
    summary="Check application and basic database read availability",
    responses=endpoint_responses(200, (503,)),
)
def health(repository: Repository) -> HealthResponse:
    repository.check_health()
    return HealthResponse()


_METRICS_RESPONSES = endpoint_responses(200, (503,))
_METRICS_RESPONSES[200]["content"] = {
    "text/plain": {"schema": {"type": "string"}}
}


@router.get(
    "/metrics", response_class=Response, tags=["Monitoring"],
    summary="Export in-memory HTTP metrics; not a database health check",
    responses=_METRICS_RESPONSES,
)
def metrics(request: Request) -> Response:
    try:
        payload = request.app.state.http_metrics.render()
    except Exception as error:
        raise HTTPException(status_code=503) from error
    return Response(content=payload, headers={"Content-Type": CONTENT_TYPE_LATEST})
